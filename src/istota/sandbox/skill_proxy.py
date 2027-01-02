"""Unix socket proxy for skill CLI commands.

Runs skill CLI commands with credentials injected server-side, so the
Claude subprocess never sees secret env vars. The protocol is one JSON
request/response per connection, newline-terminated.
"""
from istota.credentials import kdbx_import as credential_read

import json
import logging
import socket
import subprocess
import threading
from collections.abc import Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path
from time import monotonic, sleep, time
from typing import TYPE_CHECKING

from istota import skill_client
from istota.lib.egress_log import EGRESS_LOG_VAR, append_refusal, refusal_advice
from istota.lib.skill_module import bundled_skill_module, skill_argv
from istota.sandbox import peer_process
from istota.sandbox.host_paths import skill_file_env
from istota.credentials.names import VAULT_NAME_RE, label_for_display
from istota.feeds.models import ALIAS_SOURCE_SCHEME
from istota.mail.aliases import MINT_COUNTED_VAR
from istota.outbound.client import HOLD_VAR, SOCKET_VAR, STRICT_VAR
from istota.rooms.scopes import WEAK_REQUEST_REFUSAL
from istota.sandbox import cgroup as task_cgroup
from istota.sandbox.process_group import OutputLimitExceeded, kill_group_if_live, run_capture
from istota.sandbox.unix_server import (
    UnixSocketServer, arm_until, drain_queued, peer_has_closed,
)

if TYPE_CHECKING:
    from istota.outbound.checkpoint import Checkpoint

logger = logging.getLogger("istota.sandbox.skill_proxy")

#: The three paths that may ask for a shared credential, as the request
#: declares itself: a skill CLI resolving a stamped argument, the shim
#: injecting into a child process, or a value handed back to the caller.
#:
#: It is a **claim by the caller and is never verified** — the proxy knows the
#: caller is in its task's process tree, not which program inside it is asking
#: — so it decides a log level and nothing else. Anything absent or
#: unrecognised is recorded as ``read``, which is the direction that does not
#: under-report.
#:
#: All three have producers: ``skill`` is the credential stamp in
#: ``skills/_credref``, resolving a stamped argument host-side before the
#: handler runs (`browse interact --fill-credential`), and ``inject`` and
#: ``read`` are the shim's ``run`` and ``get``.
VAULT_MODES = frozenset({"skill", "inject", "read"})
VAULT_MODE_DEFAULT = "read"
OTP_MIN_REMAINING_SECONDS = 10
#: Credentials one run may ask its owner for. The page lists 20 requests per subject.
MAX_ACCESS_REQUESTS = 5

#: Their output is what a program of the model's printed, which can print a fence too.
RUNS_MODEL_PROGRAMS = frozenset({"devbox"})

#: Skills that print the addresses a feed or a bookmark holds, in a bare `url`.
PRINTS_SAVED_LINKS = frozenset({"feeds", "bookmarks"})

#: What a task is told when it asks for a value only the daemon may read.
_DAEMON_ONLY_MESSAGES = {
    "otp_not_found": "No OTP secret was found in the selected text.",
    "otp_ambiguous": "The selected text contains more than one OTP secret.",
    "invalid_otp": "The OTP secret or its settings are invalid.",
    "codes_not_found": "No recovery codes were found in the selected text.",
    "codes_inconsistent": "The recovery codes do not have a consistent shape.",
    "codes_too_many": "The selected text contains too many recovery codes.",
    "phrase_word_count": "A recovery phrase must have 12, 15, 18, 21 or 24 words.",
    "capture_auto_ambiguous": "Choose one secret candidate before capturing it.",
    "capture_download_not_text": "Recovery downloads must be UTF-8 text files without NUL bytes.",
    "capture_source_invalid": "The secret capture source is invalid.",
    "recovery_fill_not_interactive": "Recovery codes can only be used during an interactive conversation.",
    "weak_surface": WEAK_REQUEST_REFUSAL,
    "recovery_fill_format": "Only individually stored recovery codes can be filled.",
    "recovery_none_left": "No unused recovery codes remain; regenerate them on the site.",
    "credential_origin_mismatch": "This site is not bound to the credential.",
    "recovery_format": "Choose codes, phrase or block as the recovery format.",
    "credential_is_otp_seed": "Credential is an OTP seed; use browse --fill-otp",
    "credential_is_recovery": ("Credential holds recovery codes, which only the user can read, "
                               "in Settings, Credentials"),
}


def entry_fields(entry: str, values: dict[str, str]) -> dict[str, str]:
    """An entry's member names as field keys: `password`, `username`, `url`, custom.

    The entry's own name is its password, and every other member is
    `<entry>_<field>` because the vault parser named it so, so its key is the
    part after the prefix. That short key is used only when nothing else could
    land on it: not `password`, not another member's short key, and not any
    member's full name. Otherwise the member keeps its full name, which is
    unique, so no field is dropped, overwritten or mistaken for the password.
    """
    prefix = entry + "_"
    short = {m: m[len(prefix):] if m.startswith(prefix) else m
             for m in values if m != entry}
    claimed: dict[str, int] = {}
    for key in short.values():
        claimed[key] = claimed.get(key, 0) + 1
    fields: dict[str, str] = {}
    if entry in values:
        fields["password"] = values[entry]
    for member in sorted(short):
        key = short[member]
        if key == "password" or claimed[key] > 1 or key in values:
            key = member
        fields[key] = values[member]
    return fields


# Owner-only, so no other local user can ask this proxy for a credential. This
# proxy's own decision, stated here rather than inherited from the server
# lifecycle it is handed to. It keeps out no other *task*, since they all run
# as this uid; the peer check in `_handle_connection` is what does that.
SOCKET_MODE = 0o600

# How long a connection from an unrecognised peer waits for a registration
# before it is refused. `on_pid` is called after the spawn returns and the pid
# of a skill subprocess arrives down a pipe, so a child can reach the socket a
# moment before its root is known. A sibling task pays this once per refused
# connection, which is the cost to it of trying.
PEER_REGISTRATION_GRACE_SECONDS = 2.0

# Listen backlog. Connections are skill calls from one sandboxed task, and a
# model fanning out tool calls starts dozens at once; 8 overflowed (#876).
LISTEN_BACKLOG = 32

# What one task may make this process hold (#890). Connections past the first
# limit are refused from the accept loop; calls past the second wait for a slot.
DEFAULT_MAX_CONNECTIONS = 64
DEFAULT_MAX_CONCURRENT_SKILLS = 8
DEFAULT_MAX_OUTPUT_BYTES = 16 * 1024 * 1024
BUSY_REFUSAL = {
    "error": "Skill proxy is busy: too many calls at once from this task",
    "reason": "proxy_busy",
    "stdout": "",
    "stderr": "Skill proxy is busy: too many calls at once from this task\n",
    "returncode": 1,
}

# One request and the whole time it may take to arrive. A request is one JSON
# line of argv, which the client's own `execve` limit keeps far under this.
MAX_REQUEST_BYTES = 4 * 1024 * 1024
REQUEST_DEADLINE_SECONDS = 30
# The most values (arguments, lists, objects) one request may hold, counted
# before it is parsed: a parsed value costs far more memory than its bytes, and
# a parsed request is held while it waits for a slot.
MAX_REQUEST_VALUES = 10_000

# How often a call waiting for a slot checks whether the task has ended.
SLOT_POLL_SECONDS = 0.25

# How much longer than the subprocess budget a connection stays armed, so the
# handler outlives the command it is waiting on and can report the timeout
# rather than dropping the connection under it.
CONNECTION_SLACK_SECONDS = 10

# Headroom between the largest skill budget and the client's wait: the
# connection slack above, plus room for the proxy to serialize and send a
# response the size of a skill's whole stdout after the subprocess has already
# spent its full budget.
CLIENT_WAIT_MARGIN_SECONDS = 30

# The ceiling on any single skill's timeout, the global and a per-skill entry
# alike, at the *default* client wait. Derived from what `skill_client` waits
# rather than chosen: the client arms its socket before it sends, so a server
# budget past that wait means the client gives up first and the model reads a
# completed call as no answer at all. A deployment that raises
# `security.skill_client_wait_seconds` raises the ceiling with it — the config
# field is what the resolver takes, never `ISTOTA_SKILL_CLIENT_WAIT`, which
# lives in the model's own environment where a task can rewrite it
# (ISSUE-450).
MAX_SKILL_TIMEOUT_SECONDS = (
    skill_client.SKILL_CLIENT_WAIT_SECONDS - CLIENT_WAIT_MARGIN_SECONDS
)


def _usable_seconds(raw) -> int | None:
    """A usable positive whole number of seconds, or None.

    `bool` is excluded before `int()` because `int(True)` is 1 and `= true` is
    a plausible typo that would otherwise resolve to a one-second value rather
    than falling through.
    """
    if raw is None or isinstance(raw, bool):
        return None
    try:
        candidate = int(raw)
    except (TypeError, ValueError):
        return None
    return candidate if candidate > 0 else None


def effective_client_wait(client_wait) -> int:
    """The wait to derive the ceiling from: a usable configured value, or the
    client's shipped default. Same robustness rule as the per-skill entries —
    the value comes off a loaded config nothing validates, and this runs on
    the path of every skill call.

    Clamped to `skill_client.MAX_CLIENT_WAIT_SECONDS`, matching the client's
    own clamp, so an absurd configured value neither overflows
    `conn.settimeout` nor leaves the two ends deriving different waits.
    Public because `task_env` builds the client's export from this same
    function — one parse feeding both ends is what keeps a value the loader
    did not coerce (a float set programmatically, say) from giving the proxy
    a longer wait than the client arms."""
    usable = _usable_seconds(client_wait)
    if usable is None:
        return skill_client.SKILL_CLIENT_WAIT_SECONDS
    return min(usable, skill_client.MAX_CLIENT_WAIT_SECONDS)


def _ceiling_seconds(client_wait) -> int:
    """The largest budget any skill may be given under this client wait.

    Floored at one second: a wait at or under the margin is a
    misconfiguration, and a non-positive number here would reach
    `subprocess.run(timeout=...)` and `conn.settimeout(...)`, turning it into
    a raise on every call rather than a call that fails fast and is reported
    by `describe_skill_timeouts`."""
    return max(1, effective_client_wait(client_wait) - CLIENT_WAIT_MARGIN_SECONDS)

# The shipped per-skill policy, in code rather than in the config default, and
# that placement is the point (ISSUE-448). `config_mapper` maps a `dict` field
# through `coerce_dict`, which passes the operator's table through **verbatim**
# — a dict field replaces its default, it does not merge — and Ansible's own
# hash behaviour is replace too. So a `default_factory` carrying `code_review`
# would be silently dropped by an operator who wrote
# `[security.skill_proxy_timeouts]` to set *some other* skill, taking the
# review's ceiling back to the global and reintroducing the exact bug this map
# exists to fix, with only a log line to say so. Here it is not something an
# operator's table can clobber: `security.skill_proxy_timeouts` defaults to
# empty and is consulted first, so naming `code_review` there still overrides
# this, and naming anything else leaves it alone.
DEFAULT_SKILL_TIMEOUTS: dict[str, int] = {
    # The only skill that drives model calls of its own, so the only one whose
    # work is measured in minutes. 540 leaves room for the 480s per-agent budget
    # plus the review's own assembly reserve.
    "code_review": 540,
}


def resolve_skill_timeout(default: int, overrides, skill: str, client_wait=None) -> int:
    """Seconds this skill's subprocess gets: operator entry, shipped policy, global.

    `security.skill_proxy_timeout` is one number applied to every proxied call,
    and `code_review` is the only skill that drives model calls of its own — so
    the only lever on a review's budget was a limit on every other skill too,
    and the review's ceiling was that global minus an assembly reserve (240s at
    the shipped default). A per-skill entry is what lets one skill have minutes
    without handing them to the rest (ISSUE-448).

    An entry **replaces** the value below it rather than raising it. Narrowing
    one chatty skill is the same mechanism as widening the review, and reading
    the value as a floor would silently ignore half of what the map is for.

    Pure and silent. Nothing raises and nothing is trusted — `config_mapper`
    passes a table's values through uncoerced, so what arrives is whatever the
    TOML said, and this runs on the path of every skill call the deployment
    makes, where one malformed line must not be able to break them all. It does
    not log, because per-connection is the wrong cadence for a fact about the
    configuration: `describe_skill_timeouts` reports the same judgements once,
    at proxy construction, by asking this function rather than restating it.

    `client_wait` is `security.skill_client_wait_seconds` — the operator's
    statement of what the sandboxed client arms — and moves the ceiling with
    it (ISSUE-450). It must come from the loaded config, never from
    `ISTOTA_SKILL_CLIENT_WAIT`: the variable lives in the model's environment,
    and deriving the server-side cap from it would let a task widen a bound
    the operator set. `None` (or anything unusable) is the shipped 600.
    """
    resolved = default
    entry = _entry_seconds(overrides, skill)
    if entry is None:
        entry = _entry_seconds(DEFAULT_SKILL_TIMEOUTS, skill)
    if entry is not None:
        resolved = entry
    return min(resolved, _ceiling_seconds(client_wait))


def _entry_seconds(overrides, skill) -> int | None:
    """One usable positive entry from a mapping, or None for absent or unusable."""
    try:
        raw = overrides.get(skill) if overrides is not None else None
    except AttributeError:
        return None
    return _usable_seconds(raw)


def describe_skill_timeouts(default: int, overrides, client_wait=None) -> list[str]:
    """Every configured timeout whose resolved value is not what was written.

    Reported once, at proxy construction, rather than from the resolver — that
    runs per connection, so a warning there repeats for the life of the
    deployment on every skill call, which is noise rather than a diagnosis. And
    it is computed by *calling* `resolve_skill_timeout` rather than restating
    its rules, so a message here can never describe a decision the resolver did
    not make.

    Covers the unusable entry (a string, a bool, a zero) that silently falls
    through, any value clamped by the client-wait ceiling — the global
    included, which is the one an operator who never wrote a per-skill table can
    still trip — and a `skill_client_wait_seconds` that is not a positive
    number of seconds, which silently falls back to the client's shipped
    default.
    """
    notes: list[str] = []
    effective_wait = effective_client_wait(client_wait)
    ceiling = _ceiling_seconds(client_wait)
    usable = _usable_seconds(client_wait)
    if client_wait is not None and usable is None:
        notes.append(
            f"skill_client_wait_seconds is {client_wait!r}, which is not a "
            f"positive number of seconds, so the client wait is the default "
            f"{skill_client.SKILL_CLIENT_WAIT_SECONDS}s"
        )
    elif usable is not None and usable > skill_client.MAX_CLIENT_WAIT_SECONDS:
        notes.append(
            f"skill_client_wait_seconds of {client_wait!r} is past the "
            f"{skill_client.MAX_CLIENT_WAIT_SECONDS}s either end will arm, so "
            f"the client wait is {effective_wait}s"
        )
    if default > ceiling:
        notes.append(
            f"skill_proxy_timeout of {default}s is past the "
            f"{effective_wait}s the sandboxed client "
            f"waits, so every skill is being given "
            f"{ceiling}s instead"
        )
    try:
        written = dict(overrides) if overrides is not None else {}
    except (TypeError, ValueError):
        notes.append(
            f"skill_proxy_timeouts is {type(overrides).__name__}, not a table, "
            f"so every skill is being given the {default}s global"
        )
        return notes
    for skill in sorted(written, key=str):
        resolved = resolve_skill_timeout(default, written, skill, client_wait)
        if _entry_seconds(written, skill) is None:
            notes.append(
                f"skill_proxy_timeouts[{skill!r}] is {written[skill]!r}, which "
                f"is not a positive number of seconds, so {skill!r} is being "
                f"given {resolved}s"
            )
        elif resolved != written[skill]:
            notes.append(
                f"skill_proxy_timeouts[{skill!r}] of {written[skill]!r} is past "
                f"the {effective_wait}s the sandboxed "
                f"client waits, so {skill!r} is being given {resolved}s"
            )
    return notes


def _default_trusted_roots() -> frozenset[int]:
    """Roots a proxy starts with when the caller names none: none at all.

    A function rather than a constant so the test suite can stand the pytest
    process in for a task's root in one place, rather than in every test that
    talks to a proxy from its own process.
    """
    return frozenset()


def _owners_own_turn(conn, task_id: int, user_id: str, *, own_addresses=None) -> bool:
    """Whether ``task_id`` is ``user_id``'s and answers a turn they wrote,
    ancestors included (`rooms.scopes.turn_author`). ``own_addresses`` is the
    user's own addresses; without it the check can only under-trust."""
    from istota import db
    from istota.rooms.scopes import turn_author

    task = db.get_task(conn, task_id)
    return (task is not None and task.user_id == user_id
            and turn_author(conn, task, own_addresses=own_addresses) == "own")


def _log_code_review_result(task_id, stdout: str, returncode: int, *, why: str = "") -> None:
    """One daemon-side line per `code_review` call, `ok` reviews and kills included.

    The CLI's own log lines never get here: a skill process configures no
    logging, so INFO is dropped and anything louder goes to the model's stderr,
    which a kill at the ceiling discards. Never raises; the envelope still goes
    back to the caller as it came.
    """
    try:
        envelope = json.loads(stdout)
    except (TypeError, ValueError):
        envelope = None
    if not isinstance(envelope, dict):
        logger.warning(
            "code_review result task_id=%s: no envelope (%s)",
            task_id, why or f"returncode={returncode}",
        )
        return
    try:
        from istota.skills.code_review.engine import review_summary

        logger.info("code_review result task_id=%s %s", task_id, review_summary(envelope))
    except Exception:
        logger.warning("code_review result task_id=%s: unreadable envelope", task_id)


class _RequestTooLarge(Exception):
    """A request passed `MAX_REQUEST_BYTES` or `MAX_REQUEST_VALUES`."""


class _ValueCounter:
    """An upper bound on the JSON values in a request, fed chunk by chunk.

    Every value but the first follows a comma or an opening bracket, so those
    are counted, outside strings only: an argument's own text is not structure.
    """

    def __init__(self) -> None:
        self.count = 0
        self._in_string = False
        self._escape = b""

    def feed(self, chunk: bytes) -> int:
        data = self._escape + chunk
        trailing = len(data) - len(data.rstrip(b"\\"))
        # An escape split across two chunks is finished with the next one.
        self._escape = b"\\" if trailing % 2 else b""
        if self._escape:
            data = data[:-1]
        parts = data.replace(b"\\\\", b"").replace(b'\\"', b"").split(b'"')
        for part in parts[1::2] if self._in_string else parts[0::2]:
            self.count += part.count(b",") + part.count(b"[") + part.count(b"{")
        if len(parts) % 2 == 0:
            self._in_string = not self._in_string
        return self.count


def _asks_for_alias(skill: str, args: list[str]) -> bool:
    """Whether a run may make an alias address, by the one spelling of each verb
    that is counted: `email alias new` and `feeds add --url alias:NAME`."""
    args = [str(arg) for arg in args]
    if skill == "email":
        return args[:2] == ["alias", "new"]
    if skill != "feeds" or args[:1] != ["add"]:
        return False
    urls = [value for flag, value in zip(args, args[1:]) if flag == "--url"]
    urls += [arg.removeprefix("--url=") for arg in args if arg.startswith("--url=")]
    return any(url.strip().lower().startswith(ALIAS_SOURCE_SCHEME) for url in urls)


class SkillProxy:
    """Unix socket server that proxies skill CLI commands with credentials.

    Usage::

        with SkillProxy(sock_path, credential_env, base_env) as proxy:
            # Claude subprocess runs here — calls istota-skill client
            ...

    The server accepts connections, reads a JSON request, runs the skill
    CLI with merged env (base_env + credential_env), and returns the result.
    """

    def __init__(
        self,
        socket_path: Path,
        credential_env: dict[str, str],
        base_env: dict[str, str],
        timeout: int = 300,
        skill_timeouts: dict | None = None,
        client_wait_seconds: int | None = None,
        allowed_credentials: set[str] | None = None,
        skill_credential_map: dict[str, set[str]] | None = None,
        allowed_skills: frozenset[str] | None = None,
        skill_modules: dict[str, str] | None = None,
        plugin_skills: frozenset[str] = frozenset(),
        authorized_skills: frozenset[str] | None = None,
        task_id: int | None = None,
        vault_credentials: dict[str, str] | None = None,
        vault_fetch_limit: int = 0,
        vault_write_limit: int = 0,
        alias_mint_limit: int = 0,
        config=None,
        user_id: str | None = None,
        trusted_roots: Iterable[int] | None = None,
        max_connections: int = DEFAULT_MAX_CONNECTIONS,
        max_concurrent_skills: int = DEFAULT_MAX_CONCURRENT_SKILLS,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
        egress_withheld: frozenset[str] = frozenset(),
        egress_subject: str | None = None,
        checkpoint: "Checkpoint | None" = None,
    ):
        # `Reach.egress_withheld`: refused like any skill off the list, and asked
        # for in the refusal log. Only names from this set reach the log.
        self.egress_withheld = egress_withheld
        self.egress_subject = egress_subject
        self.credential_env = credential_env
        self.base_env = base_env
        self.timeout = timeout
        # Per-skill overrides of the timeout above. Resolved per *connection*
        # rather than per proxy: one proxy serves every skill a task can call,
        # so `code_review`'s minutes and `email`'s seconds have to come apart
        # inside the handler.
        self.skill_timeouts = skill_timeouts
        # `security.skill_client_wait_seconds`, from the loaded config and
        # nowhere else. Never read back from ISTOTA_SKILL_CLIENT_WAIT: that
        # export is in the model's environment, and deriving the server-side
        # ceiling from it would let a task widen a bound the operator set
        # (ISSUE-450).
        self.client_wait_seconds = client_wait_seconds
        for note in describe_skill_timeouts(
            timeout, skill_timeouts, client_wait_seconds,
        ):
            logger.warning("skill proxy: %s", note)
        self.allowed_credentials = allowed_credentials
        self.skill_credential_map = skill_credential_map
        self.allowed_skills = allowed_skills
        # Which package runs each skill, from the index (`resolve_skill_module`).
        # Exhaustive: a name missing from it is refused, never guessed at, since
        # a guess would run a plugin as `istota.skills.<name>`. None, which only
        # tests pass, means the bundled package for every name.
        self.skill_modules = skill_modules
        # Skills a plugin package runs (`is_plugin`). Spawned with no private
        # credential channel: the fd serves vault reads past the reveal
        # policy, wallet cards, OTP codes and mail account passwords, and a
        # plugin's own code runs before anything could mark it non-inheritable.
        self.plugin_skills = plugin_skills
        # Skills authorized for credential access this task. None = no filter
        # (back-compat for callers that don't pass it). Used purely for the
        # informative-rejection list returned to the client.
        self.authorized_skills = authorized_skills
        self.task_id = task_id
        # The user's shared-credential namespace (`vault_entries`), resolved
        # once at task build. A **separate dict from `credential_env`**, and
        # that separation is structural rather than tidiness: the skill
        # dispatch below merges `credential_env` wholesale into a skill
        # subprocess's environment when no per-skill map is given, so a vault
        # value living in that dict would be handed to skill CLIs that never
        # asked for it. The two name spaces also answer different questions —
        # one is a union over skill manifests, the other is whatever the user
        # put in their KDBX file — and only the vault branches read this one.
        self.vault_credentials = vault_credentials or {}
        # `security.vault_fetch_limit_per_task`; 0 is unlimited. Counted here
        # rather than in the shim, because the shim is a program in a directory
        # the model can overwrite and a hand-rolled five-line client speaks the
        # same protocol — the proxy is the only thing that sees every request.
        self.vault_fetch_limit = vault_fetch_limit
        self.vault_write_limit = vault_write_limit
        self.config = config
        self.user_id = user_id
        # The task's outbound checkpoint, told of each skill command.
        self.checkpoint = checkpoint
        self._vault_writes = 0
        self._vault_write_lock = threading.Lock()
        # `security.alias_mints_per_task`; 0 is none.
        self.alias_mint_limit = alias_mint_limit
        self._alias_mints = 0
        self._alias_mint_lock = threading.Lock()
        # Per task attempt, and that is the whole lifetime: `build_task_runtime`
        # constructs one proxy per attempt, so the counter starts at zero with
        # the attempt and is gone with it. A retry gets a fresh budget, which is
        # correct — it re-executes the prompt from a fresh message list.
        #
        # Locked because `unix_server` runs one thread per connection.
        self._vault_fetches = 0
        # `(private channel?, request type, name)` this attempt has been served
        # in full. A repeat of one is not charged (ISSUE-743); see
        # `_spend_vault_fetch`.
        self._vault_served: set[tuple[bool, str, str]] = set()
        # Names this attempt created with vault_create. They have no grant by
        # design (later tasks start narrow), but the task that made one may
        # fill it, which is the documented create-then-sign-up flow.
        self._created_names: set[str] = set()
        self._access_requests: set[str] = set()
        self._access_requests_lock = threading.Lock()
        self._captured_codes_this_attempt: dict[str, str] = {}
        self._enrollment_filled = False
        self._recovery_fill_lock = threading.Lock()
        self._vault_fetch_lock = threading.Lock()
        # The processes whose descendants this proxy serves (ISSUE-550): the
        # brain's child, reported through `on_pid`, and each skill subprocess
        # this proxy spawns, for as long as it runs. Empty until the first
        # registration, so nothing is served before the task has a process.
        # Each pid maps to its start time, so a recycled number matches nothing.
        self._peer_roots = peer_process.PeerRoots()
        for pid in (
            _default_trusted_roots() if trusted_roots is None else trusted_roots
        ):
            self.authorize_pid(pid)
        self.max_output_bytes = max_output_bytes
        # The task's cgroup, set by the caller once it exists: a skill runs on
        # the task's budget rather than the daemon's, and `cgroup.kill` at task
        # end reaches a descendant that left the process group.
        self.task_cgroup: Path | None = None
        self._skill_slots = threading.BoundedSemaphore(max_concurrent_skills)
        self._stopping = threading.Event()
        self._live_children: set[subprocess.Popen] = set()
        self._live_children_lock = threading.Lock()
        self._server = UnixSocketServer(
            socket_path,
            # Resolved per connection, not captured here: the accept loop
            # used to call `self._handle_connection` at accept time, and a
            # test substitutes it on the instance.
            lambda conn: self._handle_connection(conn),
            name="skill-proxy",
            label="Skill proxy",
            socket_mode=SOCKET_MODE,
            backlog=LISTEN_BACKLOG,
            logger=logger,
            max_connections=max_connections,
            busy_reply=json.dumps(BUSY_REFUSAL).encode("utf-8") + b"\n",
        )

    def authorize_pid(self, pid: int) -> None:
        """Serve ``pid`` and its descendants from now on.

        Pinned to the process's start time as read now. A pid that is already
        gone has no start time and is not registered: it has no descendants
        that could still ask, and registering the bare number would hand its
        authority to whatever holds it next.
        """
        pid = int(pid)
        if not self._peer_roots.authorize(pid):
            logger.warning(
                "proxy_root_unregistered task_id=%s pid=%s reason=unreadable",
                self.task_id, pid,
            )
            return

    def revoke_pid(self, pid: int) -> None:
        """Stop serving ``pid``'s tree."""
        self._peer_roots.revoke(pid)

    @property
    def trusted_roots(self) -> frozenset[int]:
        return self._peer_roots.pids

    @property
    def socket_path(self) -> Path:
        """The path the server is bound to. One copy, held by the server."""
        return self._server.socket_path

    def start(self) -> None:
        self._stopping.clear()
        self._server.start()
        logger.debug("Skill proxy started on %s", self.socket_path)

    def stop(self) -> None:
        """End the task's host-side work with it: connections, then children."""
        self._stopping.set()
        self._server.stop()
        with self._live_children_lock:
            children = list(self._live_children)
        for child in children:
            kill_group_if_live(child)
        logger.debug("Skill proxy stopped")

    def _queue_budget(self, skill_timeout: int) -> float:
        """How long a call may wait for a slot and still answer inside the client's wait."""
        return max(
            0.0,
            effective_client_wait(self.client_wait_seconds)
            - skill_timeout - CLIENT_WAIT_MARGIN_SECONDS,
        )

    def _acquire_skill_slot(self, skill_timeout: int) -> bool:
        deadline = monotonic() + self._queue_budget(skill_timeout)
        while not self._stopping.is_set():
            remaining = deadline - monotonic()
            if self._skill_slots.acquire(timeout=max(0.0, min(remaining, SLOT_POLL_SECONDS))):
                return True
            if remaining <= SLOT_POLL_SECONDS:
                return False
        return False

    def _track_child(self, proc: subprocess.Popen) -> None:
        with self._live_children_lock:
            self._live_children.add(proc)
        # `stop` may have read the set just before this add.
        if self._stopping.is_set():
            kill_group_if_live(proc)
        if self.task_cgroup is not None:
            task_cgroup.verify_placement(proc.pid, self.task_cgroup)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()

    def _peer_in_task(self, pid: int | None) -> bool:
        """Whether ``pid`` descends from a root, waiting briefly for one."""
        return self._peer_roots.contains(
            pid, grace_seconds=PEER_REGISTRATION_GRACE_SECONDS,
        )

    def _refuse_peer(self, conn: socket.socket, pid: int | None) -> None:
        # Drain the request, bounded, without acting on it. Closing a socket
        # with unread data makes Linux send a reset, which discards the refusal
        # before the client reads it and leaves it an empty answer.
        try:
            conn.settimeout(1.0)
            received = 0
            while received < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                received += len(chunk)
                if b"\n" in chunk:
                    break
        except OSError:
            pass
        logger.warning(
            "proxy_rejected task_id=%s peer_pid=%s reason=peer",
            self.task_id, pid,
        )
        # Shaped for both clients: `error`/`reason` for a credential lookup,
        # `stderr`/`returncode` for a skill call, so neither reads it as a
        # malformed answer.
        self._send_response(conn, {
            "error": "Connection is not from this task's processes",
            "reason": "peer_not_in_task",
            "stdout": "",
            "stderr": (
                "Skill proxy refused the connection: it is not from this "
                "task's processes\n"
            ),
            "returncode": 1,
        })

    def _handle_connection(self, conn: socket.socket) -> None:
        try:
            # Before the request is parsed (ISSUE-550). The socket's 0600 mode keeps
            # out other OS users and no other task, since every task runs as
            # the daemon's uid; this is what keeps out the rest. The kernel
            # names the peer, so nothing in the request is consulted.
            peer = peer_process.peer_pid(conn)
            if not self._peer_in_task(peer):
                self._refuse_peer(conn, peer)
                return

            # `settimeout` bounds each *blocking operation*, not the connection,
            # so this is the budget for the request read below and — after the
            # re-arm further down — for sending the response back. It is not an
            # end-to-end deadline and cannot expire while the handler sits in
            # `subprocess.run`, which is not a socket operation.
            #
            # Armed at the global here because the skill is not known until the
            # request is parsed.
            conn.settimeout(self.timeout + CONNECTION_SLACK_SECONDS)
            try:
                data = self._recv_all(conn)
            except _RequestTooLarge:
                drain_queued(conn)
                conn.settimeout(1)
                self._send_response(conn, {
                    "error": "Request too large",
                    "reason": "request_too_large",
                    "stdout": "",
                    "stderr": (f"Skill request too large: over {MAX_REQUEST_BYTES} bytes "
                               f"or {MAX_REQUEST_VALUES} arguments\n"),
                    "returncode": 1,
                })
                return
            if not data:
                return
            conn.settimeout(self.timeout + CONNECTION_SLACK_SECONDS)

            try:
                request = json.loads(data)
                if not isinstance(request, dict):
                    raise ValueError("a request is a JSON object")
            except (ValueError, RecursionError) as e:
                self._send_response(conn, {
                    "stdout": "",
                    "stderr": f"Invalid JSON request: {e}",
                    "returncode": 1,
                })
                return

            # Route by request type: "credential" for lookups, default for skill calls
            req_type = request.get("type")

            if req_type == "wallet_card":
                self._send_response(conn, {"ok": False, "reason": "wallet_channel_unavailable"})
                return

            if req_type in ("mail_account", "gmail_token"):
                self._send_response(conn, {"ok": False, "reason": "account_channel_unavailable"})
                return

            if req_type == "credential":
                name = request.get("name", "")
                # Scope check: if allowed_credentials is set, only return
                # credentials authorized for this task.
                if self.allowed_credentials is not None and name not in self.allowed_credentials:
                    logger.warning(
                        "proxy_rejected task_id=%s type=credential name=%s reason=not_authorized",
                        self.task_id, name,
                    )
                    self._send_response(conn, {
                        "error": f"Credential not authorized for this task: {name!r}",
                        "reason": "not_authorized_credential",
                        "name": name,
                    })
                    return
                if name not in self.credential_env:
                    logger.warning(
                        "proxy_rejected task_id=%s type=credential name=%s reason=not_present",
                        self.task_id, name,
                    )
                    self._send_response(conn, {
                        "error": f"Credential not present in environment: {name!r}",
                        "reason": "credential_not_present",
                        "name": name,
                    })
                    return
                # Manifest values have no user-controlled reveal marker. Skills
                # receive them in their host-side env, never through this read.
                if self._refuse_brokered_credential(conn, name, "credential", "read"):
                    return
                self._send_response(conn, {"value": self.credential_env[name]})
                return

            if req_type == "vault_list":
                # Not counted against the fetch limit: it returns names and no
                # values, it is the discovery step the prompt tells the model to
                # take, and one call answers what a hundred `vault_credential`
                # probes would.
                names = sorted(self.vault_credentials)
                logger.info(
                    "vault_list task_id=%s count=%d", self.task_id, len(names),
                )
                reply: dict[str, object] = {"names": names}
                if self.config is not None and self.user_id:
                    from istota import db
                    from istota.credentials.broker.bindings import get_binding
                    from istota.credentials.broker.grants import get_grant
                    with db.get_db(self.config.db_path) as database:
                        metadata = {name: get_binding(database, self.user_id, name)
                                    for name in names}
                        # Forge names are visible only when this task already
                        # has access to the token of the user's Git account.
                        from istota.credentials.broker.bindings import forge_bindings
                        for name, binding in forge_bindings(self.config.developer).items():
                            env_name = name.split(".")[1].upper() + "_TOKEN"
                            if env_name in self.credential_env:
                                metadata[name] = binding
                        if self.config.security.credential_broker.enabled:
                            granted = {name for name in metadata if self._read_refusal([name]) is None}
                        else:
                            granted = {name for name in metadata if get_grant(database, self.user_id, name)}
                        by_approval = self._needs_approval(database)
                        # Entry names, for a caller that addresses whole entries
                        # (`wordpress --site`). Membership is the vault parser's,
                        # never a name suffix, and an entry is listed only when a
                        # member is in this task's snapshot.
                        from istota.credentials.broker.bindings import credential_groups
                        entries = sorted(
                            entry for entry, members in credential_groups(database, self.user_id).items()
                            if any(member in self.vault_credentials for member in members)
                        )
                    if by_approval:
                        reply["needs_approval"] = True
                    reply["names"] = sorted(metadata)
                    reply["entries"] = entries
                    reply["credentials"] = [
                        {"name": name, "bound_hosts": (binding or {}).get("hosts", []),
                         "revealable": (binding or {}).get("revealable", False),
                         "kind": (binding or {}).get("kind", "value"),
                         "grant": "granted" if name in granted else "ungranted"}
                        for name, binding in sorted(metadata.items())
                    ]
                self._send_response(conn, reply)
                return

            if req_type in ("vault_otp", "vault_recovery_fill"):
                self._send_response(conn, {
                    "error": "Code fills require the private credential channel",
                    "reason": "invalid_credential_request",
                })
                return

            if req_type == "vault_access_request":
                self._serve_vault_access_request(conn, request)
                return

            if req_type == "vault_credential":
                self._serve_vault_credential(conn, request)
                return

            if req_type == "vault_entry":
                self._serve_vault_entry(conn, request)
                return

            if req_type == "vault_otp_set":
                self._serve_vault_otp_set(conn, request)
                return

            if req_type == "vault_secret_capture":
                if request.get("source") != "stdin":
                    self._send_response(conn, {"error": "Page capture requires the private channel",
                                               "reason": "invalid_credential_request"})
                else:
                    self._store_captured_secret(conn, request)
                return

            if req_type == "vault_recovery_set":
                self._serve_vault_recovery_set(conn, request)
                return

            if req_type == "vault_create":
                self._serve_vault_create(conn, request)
                return

            if req_type == "vault_link_request":
                self._serve_vault_link_request(conn, request)
                return

            skill = request.get("skill", "")
            args = request.get("args", [])

            # Validate skill name against CLI-capable skills from skill index
            if skill in self.egress_withheld:
                logger.warning(
                    "proxy_rejected task_id=%s type=skill skill=%s reason=egress_not_approved",
                    self.task_id, skill,
                )
                append_refusal(self.base_env.get(EGRESS_LOG_VAR), "skill", f"skill:{skill}")
                message = (
                    f"egress_not_approved: the {skill} skill is not approved for this "
                    f"task; {refusal_advice(self.egress_subject)} Do not retry."
                )
                # On stdout too: a caller of a skill parses its JSON `status` there.
                self._send_response(conn, {
                    "stdout": json.dumps({
                        "status": "error",
                        "reason": "egress_not_approved",
                        "skill": skill,
                        "error": message,
                    }) + "\n",
                    "stderr": message,
                    "returncode": 1,
                    "reason": "egress_not_approved",
                    "skill": skill,
                })
                return
            known = self.allowed_skills is None or skill in self.allowed_skills
            if known and self.skill_modules is not None:
                known = skill in self.skill_modules
            if not known:
                logger.warning(
                    "proxy_rejected task_id=%s type=skill skill=%s reason=unknown_skill",
                    self.task_id, skill,
                )
                if self.authorized_skills is not None:
                    authorized_list = sorted(self.authorized_skills)
                elif self.allowed_skills is not None:
                    authorized_list = sorted(self.allowed_skills)
                else:
                    authorized_list = sorted(self.skill_modules or ())
                self._send_response(conn, {
                    "stdout": "",
                    "stderr": (
                        f"Unknown skill: {skill!r}.\n"
                        f"Authorized skills for this task: {', '.join(authorized_list)}"
                    ),
                    "returncode": 1,
                    "reason": "unknown_skill",
                    "skill": skill,
                    "authorized_skills": authorized_list,
                })
                return


            # Scales the *response send* with this skill's own budget: a skill
            # allowed nine minutes may also take longer to hand back its stdout
            # than one allowed five, and the global is an unrelated number to
            # bound that by. The credential branch and the two rejections above
            # return before this deliberately — each answers from memory, so the
            # global is already more than any of them can need.
            skill_timeout = resolve_skill_timeout(
                self.timeout, self.skill_timeouts, skill,
                self.client_wait_seconds,
            )
            if skill_timeout != self.timeout:
                conn.settimeout(skill_timeout + CONNECTION_SLACK_SECONDS)

            if self.skill_modules is not None:
                module = self.skill_modules[skill]
            else:
                module = bundled_skill_module(skill)
            cmd = skill_argv(module, args)
            asks_for_alias = _asks_for_alias(skill, args)

            # Merge envs: base gets only the credentials this skill needs
            merged_env = dict(self.base_env)
            if self.skill_credential_map is not None:
                allowed_vars = self.skill_credential_map.get(skill, set())
                for var in allowed_vars:
                    if var in self.credential_env:
                        merged_env[var] = self.credential_env[var]
            else:
                # Backward compat: no map means all credentials
                merged_env.update(self.credential_env)

            if not self._acquire_skill_slot(skill_timeout):
                if not self._stopping.is_set():
                    self._send_response(conn, BUSY_REFUSAL)
                return

            # The wait for a slot can outlast the caller. A killed client's
            # call must not fire later, or twice if the model retried it.
            if peer_has_closed(conn):
                self._skill_slots.release()
                logger.info(
                    "proxy_call_abandoned task_id=%s skill=%s", self.task_id, skill,
                )
                return

            # argparse takes other spellings (`-- alias new`, `--ur`). They run
            # without the mark, and the skill then makes no alias.
            merged_env.pop(MINT_COUNTED_VAR, None)
            if asks_for_alias:
                if not self._spend_alias_mint(conn, skill):
                    self._skill_slots.release()
                    return
                merged_env[MINT_COUNTED_VAR] = "1"

            try:
                # Legacy skill callers can still connect back for other proxy
                # operations, and they descend from the daemon rather
                # than from the task's brain, so it is registered here for as
                # long as it runs and revoked after, so a reused pid inherits
                # nothing. The reader is joined before the revoke, so a late
                # registration cannot land after it. The cost is a `preexec_fn`,
                # which takes CPython off its vfork fast path, so each skill call
                # is a full fork of the daemon.
                spawned: list[int] = []

                def _register(pid: int) -> None:
                    spawned.append(pid)
                    self.authorize_pid(pid)

                if skill in self.plugin_skills:
                    # Somebody else's code, which nothing makes ask.
                    for name in (SOCKET_VAR, HOLD_VAR, STRICT_VAR):
                        merged_env.pop(name, None)
                    channel: AbstractContextManager[int | None] = nullcontext(None)
                else:
                    channel = self._credential_channel(skill_timeout, skill)
                output = ""
                if self.checkpoint is not None:
                    self.checkpoint.skill_started(args)
                try:
                    with channel as credential_fd, \
                            task_cgroup.placement(self.task_cgroup) as place, \
                            peer_process.reporting_pid(_register, place) as preexec, \
                            skill_file_env(merged_env) as merged_env:
                        if credential_fd is None:
                            merged_env.pop("ISTOTA_CRED_FD", None)
                            pass_fds: tuple[int, ...] = ()
                        else:
                            merged_env["ISTOTA_CRED_FD"] = str(credential_fd)
                            pass_fds = (credential_fd,)
                        result = run_capture(
                            cmd,
                            env=merged_env,
                            timeout=skill_timeout,
                            preexec_fn=preexec,
                            pass_fds=pass_fds,
                            max_output_bytes=self.max_output_bytes,
                            on_spawn=self._track_child,
                        )
                    if skill not in RUNS_MODEL_PROGRAMS:
                        output = result.stdout
                finally:
                    with self._live_children_lock:
                        self._live_children = {
                            child for child in self._live_children
                            if child.returncode is None
                        }
                    self._skill_slots.release()
                    for pid in spawned:
                        self.revoke_pid(pid)
                    # Before any answer.
                    if self.checkpoint is not None:
                        self.checkpoint.skill_printed(
                            output, every_url=skill in PRINTS_SAVED_LINKS)
                if skill == "code_review":
                    _log_code_review_result(self.task_id, result.stdout, result.returncode)
                self._send_response(conn, {
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                    "returncode": result.returncode,
                })
            except subprocess.TimeoutExpired:
                if skill == "code_review":
                    _log_code_review_result(
                        self.task_id, "", 124,
                        why=f"killed at the {skill_timeout}s proxy ceiling",
                    )
                self._send_response(conn, {
                    "stdout": "",
                    "stderr": f"Skill command timed out after {skill_timeout}s",
                    "returncode": 124,
                })
            except OutputLimitExceeded as e:
                logger.warning(
                    "proxy_output_limit task_id=%s skill=%s limit=%d",
                    self.task_id, skill, e.limit,
                )
                if skill == "code_review":
                    _log_code_review_result(
                        self.task_id, "", 1, why=f"output passed {e.limit} bytes",
                    )
                self._send_response(conn, {
                    "stdout": "",
                    "stderr": (
                        f"Skill stopped: its output passed the {e.limit} byte limit "
                        "and nothing was kept\n"
                    ),
                    "returncode": 1,
                })
            except Exception as e:
                if skill == "code_review":
                    _log_code_review_result(
                        self.task_id, "", 1, why=f"failed to run: {type(e).__name__}",
                    )
                self._send_response(conn, {
                    "stdout": "",
                    "stderr": f"Failed to run skill: {e}",
                    "returncode": 1,
                })

        except Exception:
            logger.debug("Error handling proxy connection", exc_info=True)
        finally:
            try:
                conn.close()
            except OSError:
                pass

    @contextmanager
    def _credential_channel(self, timeout: int, skill: str | None = None) -> Iterator[int]:
        """A private endpoint owned by one skill invocation, never a task.

        ``skill`` is the skill this proxy is about to spawn, never a name from
        a request; the channel serves a ``mail_account`` or a ``gmail_token``
        only to ``email``.
        """
        server, child = socket.socketpair()
        server.settimeout(timeout + CONNECTION_SLACK_SECONDS)
        worker = threading.Thread(
            target=self._serve_credential_channel, args=(server,),
            kwargs={"skill": skill}, daemon=True,
            name="skill-credential-fd",
        )
        try:
            worker.start()
            yield child.fileno()
        finally:
            # Shutdown wakes the reader even if the skill leaked a duplicate.
            # Join before returning the skill result, on failures and timeouts too.
            try:
                server.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            child.close()
            if worker.ident is not None:
                worker.join()
            server.close()

    def _serve_credential_channel(self, conn: socket.socket, skill: str | None = None) -> None:
        """Only credential reads, with server-owned skill provenance."""
        try:
            with conn.makefile("rb") as reader:
                while True:
                    # Requests contain a name, not values. Bound malformed input
                    # and retain framing when several requests arrive together.
                    line = reader.readline(65537)
                    if not line:
                        return
                    if len(line) > 65536 or not line.endswith(b"\n"):
                        return
                    try:
                        request = json.loads(line)
                    except (ValueError, UnicodeError):
                        return
                    req_type = request.get("type") if isinstance(request, dict) else None
                    if req_type not in ("vault_credential", "vault_entry", "vault_otp", "wallet_card",
                                        "mail_account", "gmail_token",
                                        "vault_recovery_target", "vault_recovery_set",
                                        "vault_secret_capture", "vault_recovery_fill"):
                        self._send_response(conn, {
                            "error": "Private channel accepts credential reads only",
                            "reason": "invalid_credential_request",
                        })
                        return
                    if req_type == "vault_recovery_fill":
                        self._serve_vault_recovery_fill(conn, request)
                    elif req_type == "vault_recovery_target":
                        self._serve_vault_recovery_target(conn, request)
                    elif req_type == "vault_secret_capture":
                        self._store_captured_secret(conn, request)
                    elif req_type == "vault_recovery_set":
                        self._serve_vault_recovery_set(conn, request)
                    elif req_type == "wallet_card":
                        self._serve_wallet_card(conn, request)
                    elif req_type == "mail_account":
                        self._serve_mail_account(conn, request, skill)
                    elif req_type == "gmail_token":
                        self._serve_gmail_token(conn, request, skill)
                    elif req_type == "vault_otp":
                        self._serve_vault_otp(conn, request)
                    elif req_type == "vault_entry":
                        self._serve_vault_entry(conn, request, trusted_skill=True)
                    else:
                        self._serve_vault_credential(conn, request, trusted_skill=True)
        except OSError:
            # The owning invocation closed, timed out, or stopped reading.
            pass
        except Exception:
            logger.warning("Private credential channel failed task_id=%s", self.task_id)
        finally:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _serve_wallet_card(self, conn: socket.socket, request: dict) -> None:
        from istota import db
        from istota.wallet.purchases import WalletRefusal, claim_fill

        purchase_id = request.get("purchase_id")
        if type(purchase_id) is not int or not 0 < purchase_id <= 2**63 - 1:
            self._send_response(conn, {"ok": False, "reason": "purchase_not_found"})
            return
        try:
            if self.config is None or not self.user_id or self.task_id is None:
                raise WalletRefusal("wallet_unavailable")
            with db.get_db(self.config.db_path) as database:
                grant = claim_fill(database, self.config, user_id=self.user_id,
                                   task_id=self.task_id, purchase_id=purchase_id)
        except WalletRefusal as exc:
            logger.info("wallet fill refused purchase_id=%s reason=%s", purchase_id, exc.reason)
            self._send_response(conn, {"ok": False, "reason": exc.reason})
            return
        except Exception as exc:
            logger.error("wallet fill failed purchase_id=%s exception=%s", purchase_id, type(exc).__name__)
            self._send_response(conn, {"ok": False, "reason": "wallet_error"})
            return
        # Commit before sending: a disconnected reader still spends this fill.
        self._send_response(conn, {"fields": grant.fields, "bound_hosts": grant.bound_hosts})

    def _mail_posture(self) -> tuple[bool, dict | None]:
        """Whether this task answers mail as its job's correspondent, and the trigger.

        Read from this proxy's own snapshot of `job_posture.TRIGGER_VAR`, which the
        daemon set from the task's reach; nothing a skill CLI sends decides it. A
        value that does not parse is still the posture, bound to nothing.
        """
        from istota.mail import job_posture

        raw = self.base_env.get(job_posture.TRIGGER_VAR)
        if raw is None:
            return False, None
        return True, job_posture.parse_trigger(raw)

    def _serve_mail_account(self, conn: socket.socket, request: dict, skill: str | None) -> None:
        """One connected mail account's sign-in, for one purpose, to ``email``.

        Answered for ``self.user_id`` and ``self.task_id``; the request
        contributes only the id and the purpose. Not charged against the vault
        fetch budget: a mail account is not a vault entry, and the read is
        bounded by the account's owner, the skill and the turn instead.
        """
        account_id = request.get("account_id")
        purpose = request.get("purpose")
        logged_id = account_id if type(account_id) is int else None
        logged_purpose = purpose if purpose in ("read", "send") else None

        def refuse(reason: str) -> None:
            logger.info(
                "mail_account refused task_id=%s account_id=%s purpose=%s reason=%s",
                self.task_id, logged_id, logged_purpose, reason,
            )
            self._send_response(conn, {"ok": False, "reason": reason})

        if skill != "email":
            refuse("skill_not_permitted")
            return
        if type(account_id) is not int or not 0 < account_id <= 2**63 - 1:
            refuse("account_not_found")
            return
        if purpose not in ("read", "send"):
            refuse("invalid_credential_request")
            return
        if self.config is None or not self.user_id or self.task_id is None:
            refuse("account_channel_unavailable")
            return
        posture, trigger = self._mail_posture()
        if posture and (trigger is None or trigger.get("kind") != "imap"):
            refuse("posture_refused")
            return
        settings = self.config.mail_accounts
        if not settings.enabled:
            refuse("mail_accounts_disabled")
            return
        from istota import db
        from istota.mail import accounts
        from istota.mail.support import own_addresses

        try:
            with db.get_db(self.config.db_path) as database:
                # A correspondent's mail runs as the host; behind the turn's
                # allowlist, this keeps it out of the host's other boxes.
                someone_else = not _owners_own_turn(
                    database, self.task_id, self.user_id,
                    own_addresses=own_addresses(self.config, self.user_id),
                )
                # A job's correspondent posture reaches the trigger's account alone.
                other_account = False
                if posture:
                    row = accounts.get_account_by_id(database, self.user_id, account_id)
                    other_account = row is None or trigger is None or row.slug != trigger["account"]
            if someone_else:
                refuse("not_owner_turn")
                return
            if other_account:
                refuse("posture_refused")
                return
            resolved = accounts.resolve_for_daemon(
                self.config.db_path, self.user_id, account_id,
                purpose=purpose, settings=settings,
            )
        except Exception as exc:
            logger.error(
                "mail_account failed task_id=%s account_id=%s purpose=%s exception=%s",
                self.task_id, account_id, purpose, type(exc).__name__,
            )
            self._send_response(conn, {"ok": False, "reason": "mail_account_error"})
            return
        if isinstance(resolved, accounts.Unresolved):
            refuse(resolved.reason)
            return
        logger.info(
            "mail_account served task_id=%s account_id=%s purpose=%s",
            self.task_id, account_id, purpose,
        )
        self._send_response(conn, accounts.login_blocks(resolved))

    def _serve_gmail_token(self, conn: socket.socket, request: dict, skill: str | None) -> None:
        """A Gmail access token for ``self.user_id``'s Google connection, to ``email``.

        The email CLI holds no master key, so it cannot read the stored token;
        this mints one per call, which also keeps an expired one out of a long
        task. The request contributes only the purpose. A task withholding
        ``google_workspace`` (a limited job with no ``skill:google_workspace``
        grant) is refused, since gws needs that approval for the same mailbox.
        Not charged against the vault fetch budget.

        A job answering mail as a correspondent (the proxy's snapshot holds a
        trigger) withholds ``google_workspace`` always, so for it the job's own
        grant is `job_posture.GMAIL_GRANTED_VAR`, a Gmail trigger is required,
        and the token is minted with the Gmail scopes alone and never stored
        (`google_tokens.narrowed_token_for`): the user's token also reaches Drive
        and the rest. A narrowing Google refuses is refused, never widened.
        """
        purpose = request.get("purpose")
        logged_purpose = purpose if purpose in ("read", "send") else None

        def refuse(reason: str) -> None:
            logger.info(
                "gmail_token refused task_id=%s purpose=%s reason=%s",
                self.task_id, logged_purpose, reason,
            )
            self._send_response(conn, {"ok": False, "reason": reason})

        if skill != "email":
            refuse("skill_not_permitted")
            return
        if purpose not in ("read", "send"):
            refuse("invalid_credential_request")
            return
        if self.config is None or not self.user_id or self.task_id is None:
            refuse("account_channel_unavailable")
            return
        from istota import db
        from istota.credentials import google_tokens
        from istota.mail import gmail_api, job_posture
        from istota.mail.support import own_addresses
        from istota.sandbox.host_paths import WITHHELD_SCOPES_VAR

        posture, trigger = self._mail_posture()
        if posture and (trigger is None or trigger.get("kind") != "gmail"):
            refuse("posture_refused")
            return
        if posture:
            granted = self.base_env.get(job_posture.GMAIL_GRANTED_VAR) == "1"
        else:
            withheld = {
                name.strip()
                for name in (self.base_env.get(WITHHELD_SCOPES_VAR) or "").split(",")
                if name.strip()
            }
            granted = "google_workspace" not in withheld
        reason = None
        token = None
        try:
            with db.get_db(self.config.db_path) as database:
                access = gmail_api.gmail_access(database, self.config, self.user_id)
                if access is None:
                    reason = "gmail_not_connected"
                elif not _owners_own_turn(
                    database, self.task_id, self.user_id,
                    own_addresses=own_addresses(self.config, self.user_id),
                ):
                    reason = "not_owner_turn"
                elif not granted:
                    reason = "gmail_not_granted_to_task"
                elif purpose == "send" and access.level != "full":
                    reason = "gmail_read_only"
                elif posture:
                    scopes = job_posture.gmail_token_scopes(
                        google_tokens.usable_scopes(database, self.config, self.user_id) or [],
                        purpose,
                    )
                    try:
                        if scopes:
                            token = google_tokens.narrowed_token_for(
                                database, self.config, self.user_id, scopes,
                            )
                    except google_tokens.NarrowingRefused:
                        reason = "gmail_narrowing_refused"
                    else:
                        if not token:
                            reason = "reconnect_needed"
                else:
                    token = google_tokens.access_token_for(database, self.config, self.user_id)
                    if not token:
                        reason = "reconnect_needed"
        except Exception as exc:
            logger.error(
                "gmail_token failed task_id=%s purpose=%s exception=%s",
                self.task_id, purpose, type(exc).__name__,
            )
            self._send_response(conn, {"ok": False, "reason": "gmail_token_error"})
            return
        if reason is not None:
            refuse(reason)
            return
        logger.info("gmail_token served task_id=%s purpose=%s", self.task_id, purpose)
        self._send_response(conn, {"token": token})

    def _spend_vault_fetch(
        self, private: bool, request_type: str, name: str,
    ) -> tuple[int, bool]:
        """Charge a fetch unless this is a repeat. ``(count, within)``.

        **The cap counts credentials, not reads** (ISSUE-743). A request for a
        name already served in full this attempt, on the same channel, is free:
        the reader already holds the value, so a repeat discloses nothing. The
        channel is part of the key because the private channel's reader is a
        skill subprocess and never the model; a value served there is not one
        the model holds. Every other request is charged, whether or not the
        name resolves, because counting only successful lookups would make
        probing for absent names free, which is the enumeration the cap exists
        to bound. A free repeat still runs every check after this one, so a
        grant revoked mid-attempt still refuses. Two concurrent first reads of
        one name are both charged, since the mark lands only after a full
        serve; that overcharges and never undercharges.
        """
        with self._vault_fetch_lock:
            if (private, request_type, name) in self._vault_served:
                return self._vault_fetches, True
            self._vault_fetches += 1
            count = self._vault_fetches
        limit = self.vault_fetch_limit
        return count, not limit or count <= limit

    def _mark_vault_served(self, private: bool, request_type: str, name: str) -> None:
        """Record a read answered in full, after every check passed."""
        with self._vault_fetch_lock:
            self._vault_served.add((private, request_type, name))

    def _refuse_fetch_limit(self, conn: socket.socket, request_type: str, count: int) -> None:
        """The over-budget answer, the same for every name and both read types.

        It names no credential, so a present and an absent name get one reply
        and the cap cannot be used to enumerate the namespace.
        """
        logger.warning(
            "proxy_rejected task_id=%s type=%s "
            "count=%d limit=%d reason=vault_credential_limit",
            self.task_id, request_type, count, self.vault_fetch_limit,
        )
        self._send_response(conn, {
            "error": (
                f"Shared credential fetch limit reached for this task "
                f"({self.vault_fetch_limit})"
            ),
            "reason": "vault_credential_limit",
        })

    def _spend_vault_write(self, conn: socket.socket) -> bool:
        """Charge one write to this attempt's budget; refuse past it. Refusals count."""
        with self._vault_write_lock:
            self._vault_writes += 1
            count = self._vault_writes
        if self.vault_write_limit <= 0 or count > self.vault_write_limit:
            self._send_response(conn, {
                "error": "Vault write limit reached or writes disabled",
                "reason": "vault_write_limit",
            })
            return False
        return True

    def _spend_alias_mint(self, conn: socket.socket, skill: str) -> bool:
        """Charge one run that makes an alias; refuse past the budget. Refusals count."""
        with self._alias_mint_lock:
            self._alias_mints += 1
            count = self._alias_mints
        if count <= self.alias_mint_limit:
            return True
        logger.warning(
            "proxy_rejected task_id=%s type=skill skill=%s count=%d limit=%d "
            "reason=alias_mint_limit", self.task_id, skill, count, self.alias_mint_limit,
        )
        message = (
            f"Limit reached: one task may ask for {self.alias_mint_limit} alias addresses. "
            "Do not retry."
        )
        # On stdout too: a caller of a skill parses its JSON `status` there.
        self._send_response(conn, {
            "stdout": json.dumps({
                "status": "error", "reason": "alias_mint_limit", "error": message,
            }) + "\n",
            "stderr": message,
            "returncode": 1,
            "reason": "alias_mint_limit",
        })
        return False

    def _serve_vault_create(self, conn: socket.socket, request: dict) -> None:
        """Generate and store one credential host-side; return names only (ISSUE-686).

        The credential lives in the secrets table as ``source="generated"``;
        no shared file is written.
        """
        from istota import db
        from istota.mail import aliases
        from istota.mail import support as email_support
        from istota.credentials import generated
        from istota.credentials import names as secrets_vault
        from istota.notifications.resolvers import task_alert
        from istota.notifications.store import deliver_pending

        if not self._spend_vault_write(conn):
            return

        def refuse(reason: str, message: str) -> None:
            self._send_response(conn, {"error": message, "reason": reason})

        config, user_id = self.config, self.user_id
        if config is None or not user_id:
            refuse("vault_not_configured", "No credential store is available to this task")
            return
        refusal = secrets_vault.vault_isolation_refusal(config, user_id)
        if refusal:
            refuse("vault_isolation_required", refusal)
            return
        slug = request.get("slug")
        username = request.get("username")
        url = request.get("url", "")
        length = request.get("length", 24)
        symbols = request.get("symbols", True)
        if not isinstance(slug, str) or not slug or not isinstance(url, str):
            refuse("vault_write_refused", "A slug and string URL are required")
            return
        name, username_name, url_name = secrets_vault.generated_entry_names(slug)
        if (secrets_vault.slug_name((slug,)) != slug
                or name is None or username_name is None or url_name is None
                or secrets_vault.slug_name((credential_read.VAULT_WRITE_GROUP, slug, "totp")) is None):
            refuse("vault_write_refused",
                   "The slug must be lowercase letters, digits and underscores, and short enough "
                   "for its field names")
            return
        if any(value != value.strip() for value in (url, username or "")):
            refuse("vault_write_refused", "Credential fields cannot have surrounding whitespace")
            return
        signup_address = None
        by_alias = bool(username is None and config.email.enabled and config.email.bot_email
                        and config.email.catchall_domain)
        if by_alias:
            username = ""  # drawn below, once nothing else can refuse the request
        elif username is None and config.email.enabled and config.email.bot_email:
            # Never the bare address: a tag on that one is the user's own mail.
            bot_address = email_support.plus_address(config, user_id)
            if bot_address:
                if f"{user_id}+{slug}" in config.users:
                    refuse("vault_write_refused", "Signup address belongs to another user")
                    return
                local, domain = bot_address.rsplit("@", 1)
                signup_address = f"{local}+{slug}@{domain}"
                username = signup_address
        if username is None:
            user = config.users.get(user_id)
            addresses = getattr(user, "email_addresses", ()) if user else ()
            username = next((address for address in addresses if address), None)
        if not isinstance(username, str) or not (username or by_alias):
            refuse("username_required", "Give a username or configure the user's email address")
            return
        if isinstance(length, bool) or not isinstance(length, int) or not isinstance(symbols, bool):
            refuse("vault_write_refused", "Invalid password policy")
            return
        try:
            password = secrets_vault.generate_password(secrets_vault.PasswordPolicy(
                length=length, require_symbols=symbols, allow_symbols=symbols,
            ))
        except secrets_vault.VaultError as exc:
            refuse(type(exc).__name__, str(exc))
            return
        for value in (password, username, url):
            if len(value.encode("utf-8", "surrogatepass")) > secrets_vault.VAULT_MAX_VALUE_BYTES:
                refuse("vault_write_refused", "A credential field is too large")
                return

        reserved_tag = False
        reserved_alias: aliases.Alias | None = None

        def cancel_signup() -> None:
            with db.get_db(config.db_path) as db_conn:
                if reserved_tag:
                    db.cancel_signup_tag(db_conn, user_id, slug)
                if reserved_alias is not None:
                    aliases.cancel_signup(db_conn, reserved_alias)

        try:
            if by_alias:
                with db.get_db(config.db_path) as db_conn:
                    db_conn.execute("BEGIN IMMEDIATE")
                    reserved_alias = aliases.reserve_signup(db_conn, config, user_id, slug)
                username = reserved_alias.alias
            elif signup_address:
                with db.get_db(config.db_path) as db_conn:
                    reserved_tag = db.reserve_signup_tag(db_conn, user_id, slug)
                if not reserved_tag:
                    # A killed task can leave the reservation pending. After five
                    # minutes it is reclaimed unless the credential was stored.
                    with db.get_db(config.db_path) as db_conn:
                        present = db_conn.execute(
                            "SELECT 1 FROM secrets WHERE user_id=? AND service=? AND key=?",
                            (user_id, secrets_vault.VAULT_ENTRY_SERVICE, name),
                        ).fetchone() is not None
                        reserved_tag = db.reconcile_stale_signup_tag(
                            db_conn, user_id, slug, present_in_vault=present,
                        )
                    if not reserved_tag:
                        raise generated.GeneratedCredentialError(
                            "VaultWriteRefused", "signup address already used")
            with db.get_db(config.db_path) as db_conn:
                db_conn.execute("BEGIN IMMEDIATE")
                generated.create(db_conn, user_id, name=name, username=username,
                                 password=password, url=url, actor=f"task:{self.task_id}")
                # In the credential's own transaction, so that one left reserved
                # never belongs to a stored credential.
                if reserved_alias is not None and not aliases.activate_signup(
                        db_conn, reserved_alias):
                    raise generated.GeneratedCredentialError(
                        "VaultWriteRefused", "the signup address was not kept, try again")
        except aliases.AliasRefused as exc:
            refuse(exc.reason, str(exc))
            return
        except generated.GeneratedCredentialError as exc:
            cancel_signup()
            refuse("VaultWriteRefused", str(exc))
            return
        except Exception:
            cancel_signup()
            raise

        # Stored. Nothing below may turn this into a refusal inviting a retry.
        self.vault_credentials.update({name: password, username_name: username})
        if url:
            self.vault_credentials[url_name] = url
        self._created_names.update((name, username_name, url_name))
        granted = None
        if self.task_id:
            from istota.credentials.broker.grants import grant_created_entry
            try:
                with db.get_db(config.db_path) as db_conn:
                    granted = grant_created_entry(db_conn, user_id, name, int(self.task_id))
            except Exception:
                logger.exception("vault_create task_id=%s: conversation grant failed", self.task_id)
        by_approval = False
        try:
            with db.get_db(config.db_path) as db_conn:
                by_approval = self._needs_approval(db_conn)
        except Exception:
            logger.exception("vault_create task_id=%s: approval check failed", self.task_id)
        confirmation_readable = reserved_alias is not None
        if signup_address:
            try:
                with db.get_db(config.db_path) as db_conn:
                    confirmation_readable = db.activate_signup_tag(db_conn, user_id, slug)
            except Exception:
                logger.exception("vault_create task_id=%s: signup tag could not be opened", self.task_id)
        try:
            with db.get_db(config.db_path) as db_conn:
                raised = task_alert.write(
                    db_conn, user_id,
                    dedup_key=f"vault-created:{task_alert._slug(name, limit=64)}",
                    title=f"Istota created {name}",
                    body="A credential was generated and stored in Istota." + (
                        " Only the task that created it can use it until you approve it under "
                        "Credentials on the page of the assignment or job that made it."
                        if by_approval else
                        " Only the task that created it can use it until you grant it "
                        "in Settings, Credentials." if granted is None else
                        " Interactive turns in the conversation that created it can use it, "
                        "but scheduled runs, including the job that created it, cannot "
                        "until you widen it in Settings, Credentials." if granted[1] else
                        " Later tasks in the conversation that created it can use it; "
                        "widen or revoke that in Settings, Credentials."
                    ),
                    severity="warning", actionable=True,
                    params={"task_id": self.task_id, "status": "vault_created"},
                )
            if raised is not None:
                deliver_pending(config, [raised])
        except Exception:
            logger.warning("vault_create task_id=%s: notice could not be sent", self.task_id)
        self._send_response(conn, {
            "name": name, "username_name": username_name,
            "url_name": url_name, "username": username,
            "confirmation_readable": confirmation_readable,
        })

    def _serve_vault_link_request(self, conn: socket.socket, request: dict) -> None:
        """Send the user a one-use link to enter a credential themselves; return metadata only.

        The link is issued and its message queued for the user's private room
        in one transaction (`secret_links.issue_and_queue`, which the
        `google_workspace connect-link` verb shares), so neither the token nor
        the address reaches the reply, a log line or the task. The gates run in
        a fixed order, each refusal a fixed ``reason`` (secret-entry-links spec,
        "Gates at issue time"); a refusal after the budget writes nothing.
        """
        from istota.credentials import local
        from istota.credentials import names as secrets_vault
        from istota.webui import secret_links

        if not self._spend_vault_write(conn):
            return

        def refuse(reason: str, message: str) -> None:
            logger.info("vault_link_request refused task_id=%s reason=%s", self.task_id, reason)
            self._send_response(conn, {"error": message, "reason": reason})

        config, user_id, task_id = self.config, self.user_id, self.task_id
        if config is None or not user_id or type(task_id) is not int:
            refuse("vault_not_configured", "No credential store is available to this task")
            return
        name, url, username = request.get("name"), request.get("url"), request.get("username", False)
        try:
            refused = secret_links.turn_refusal(config, user_id, task_id)
        except Exception as exc:
            logger.error("vault_link_request task_id=%s failed: %s", task_id, type(exc).__name__)
            refuse("store_failed", "Could not create the link")
            return
        if refused is not None:
            refuse(refused.reason, refused.message)
            return
        refusal = secrets_vault.vault_isolation_refusal(config, user_id)
        if refusal:
            refuse("vault_isolation", refusal)
            return
        refused = secret_links.origin_refusal(config)
        if refused is not None:
            refuse(refused.reason, refused.message)
            return
        try:
            name = local._check_name(name)[0]
        except local.LocalCredentialError as exc:
            refuse("bad_name", str(exc))
            return
        if type(username) is not bool:
            refuse("bad_request", "username must be true or false")
            return

        host = secret_links.link_host(url)
        # For an existing name the save keeps the stored binding, so the message
        # names its hosts, as the form does, rather than the URL asked with.
        shown = {"hosts": host}

        def check(database) -> None:
            from istota.credentials.broker import bindings

            if (name in local._taken_names(database, user_id)
                    and not local.is_local(database, user_id, name)):
                raise secret_links.LinkRefused("not_local", "That name belongs to a credential edited elsewhere")
            if host is None:
                raise secret_links.LinkRefused("bad_url", "Give the site as a hostname or https URL, with no path")
            if local.is_local(database, user_id, name):
                stored = (bindings.get_entry_binding(database, user_id, name) or {}).get("hosts") or []
                if stored:
                    shown["hosts"] = ", ".join(stored)

        message = "link.credential.username_password" if username else "link.credential.password"

        def compose(address: str, expires: str, r) -> str:
            return r(message, name=name, hosts=shown["hosts"], address=address, expires=expires)

        try:
            link, delivered_to = secret_links.issue_and_queue(
                config, user_id=user_id, task_id=task_id, intent="credential",
                params={"name": name, "url": url, "username": username},
                compose=compose, check=check,
            )
        except secret_links.LinkRefused as exc:
            refuse(exc.reason, exc.message)
            return
        except Exception as exc:
            logger.error("vault_link_request task_id=%s failed: %s", task_id, type(exc).__name__)
            refuse("store_failed", "Could not create the link")
            return
        logger.info(
            "vault_link_request task_id=%s link_id=%s name=%s delivered_to=%s",
            task_id, link.id, label_for_display(name), delivered_to,
        )
        self._send_response(conn, {
            "name": name, "host": shown["hosts"], "expires_at": secret_links.iso_expiry(link),
            "delivered_to": delivered_to,
        })

    def _serve_vault_otp_set(self, conn: socket.socket, request: dict) -> None:
        self._store_captured_secret(conn, {**request, "kind": "otp", "text": request.get("otp"),
                                           "source": "stdin"}, legacy="otp")

    def _recovery_reach_refusal(self, name: str) -> tuple[str, str] | None:
        """Whether this task may touch ``name``'s recovery codes; ``(reason, message)`` if not.

        A save replaces the stored set, so it is held to what a read of the
        entry needs: in this task's snapshot, and granted to it when the
        broker is on, unless this attempt created it.
        """
        label = label_for_display(name)
        if name not in self.vault_credentials:
            return "vault_credential_not_present", f"No shared credential named {label!r}"
        if (self.config is not None and self.config.security.credential_broker.enabled
                and name not in self._created_names):
            reason = self._skill_grant_refusal(name)
            if reason:
                return reason, f"Credential {label!r} is not granted to this task"
        return None

    def _serve_vault_recovery_target(self, conn: socket.socket, request: dict) -> None:
        """Where ``browse --save-recovery`` may read codes for ``name`` (ISSUE-688).

        Hosts for a name in this task's reach, which ``vault_list`` already
        shows, so it spends no budget; the save that follows spends the write.
        """
        from istota import db
        from istota.credentials import generated
        from istota.credentials import names as vault
        from istota.credentials.broker.bindings import get_binding

        def refuse(reason, message):
            self._send_response(conn, {"error": f"{message} ({reason})", "reason": reason})

        name = request.get("name")
        if self.config is None or not self.user_id:
            refuse("vault_not_configured", "No credential store is available to this task")
            return
        if vault.vault_isolation_refusal(self.config, self.user_id):
            refuse("vault_isolation_required", "The credential store is not isolated")
            return
        if not isinstance(name, str) or not name:
            refuse("recovery_set_not_generated", "An entry name is required")
            return
        reach = self._recovery_reach_refusal(name)
        if reach:
            refuse(*reach)
            return
        with db.get_db(self.config.db_path) as database:
            if not generated.is_generated(database, self.user_id, name):
                refuse("recovery_set_not_generated",
                       "Recovery codes can be saved only for a credential Istota generated")
                return
            hosts = (get_binding(database, self.user_id, name) or {}).get("hosts", [])
        if not hosts:
            refuse("credential_unbound", "The credential has no site to read the codes from")
            return
        self._send_response(conn, {"name": name, "bound_hosts": hosts})

    def _serve_vault_recovery_fill(self, conn, request):
        from istota import db
        from istota.credentials import generated, names, recovery_fill
        from istota.relay.requests import RequestError

        name, host = request.get("name"), request.get("host")
        try:
            if self.config is None or not self.user_id:
                raise recovery_fill.RecoveryFillError("vault_not_configured")
            if names.vault_isolation_refusal(self.config, self.user_id):
                raise recovery_fill.RecoveryFillError("vault_isolation_required")
            if not isinstance(name, str) or not name:
                raise recovery_fill.RecoveryFillError("recovery_set_not_generated")
            reach = self._recovery_reach_refusal(name)
            if reach:
                raise recovery_fill.RecoveryFillError(reach[0])
            with self._recovery_fill_lock, db.get_db(self.config.db_path) as database:
                enrollment = (not self._enrollment_filled and
                              self._captured_codes_this_attempt.get(name) == host and isinstance(host, str))
                code = recovery_fill.claim(database, user_id=self.user_id, task_id=self.task_id,
                                           name=name, host=host, enrollment=enrollment)
                if code is None:
                    recovery_fill.request(database, user_id=self.user_id, task_id=self.task_id, name=name, host=host)
                    reply: dict[str, object] = {"held": True}
                else:
                    if enrollment:
                        self._enrollment_filled = True
                    state = generated.recovery_state(database, self.user_id, name)
                    reply = {"code": code, "bound_hosts": [host],
                             "remaining": state["remaining"] if state is not None else None}
            self._send_response(conn, reply)
        except (recovery_fill.RecoveryFillError, RequestError) as exc:
            reason = str(exc)
            self._send_response(conn, {"reason": reason, "error": _DAEMON_ONLY_MESSAGES.get(reason, reason)})

    def _serve_vault_recovery_set(self, conn: socket.socket, request: dict) -> None:
        self._store_captured_secret(conn, {**request, "kind": request.get("format", "block"),
                                           "source": "stdin"}, legacy="recovery")

    def _store_captured_secret(self, conn: socket.socket, request: dict, *, legacy=None) -> None:
        with self._recovery_fill_lock:
            self._store_captured_secret_locked(conn, request, legacy=legacy)

    def _store_captured_secret_locked(self, conn: socket.socket, request: dict, *, legacy=None) -> None:
        from istota import db
        from istota.credentials import audit, generated, names
        from istota.lib import secret_shapes, totp
        from istota.notifications.resolvers import task_alert
        from istota.notifications.store import deliver_pending

        name, kind = request.get("name"), request.get("kind")

        def refuse(reason, message=None):
            message = message or _DAEMON_ONLY_MESSAGES.get(reason, "The secret could not be captured")
            logger.info("vault_secret_capture task_id=%s name=%s kind=%s refused=%s",
                        self.task_id, label_for_display(name or ""), kind, reason)
            self._send_response(conn, {"error": f"{message} ({reason})", "reason": reason})

        if not self._spend_vault_write(conn):
            return
        config, user_id = self.config, self.user_id
        if config is None or not user_id:
            refuse("vault_not_configured")
            return
        if names.vault_isolation_refusal(config, user_id):
            refuse("vault_isolation_required")
            return
        text, source = request.get("text"), request.get("source", "stdin")
        if not isinstance(name, str) or not name or not isinstance(text, str):
            refuse("invalid_otp" if kind == "otp" else "recovery_empty")
            return
        if (kind not in ("otp", "codes", "phrase", "block") or source not in ("page", "download", "stdin")
                or (kind == "block" and source != "stdin")):
            refuse("capture_source_invalid")
            return
        reach = self._recovery_reach_refusal(name)
        if reach:
            refuse(*reach)
            return
        try:
            # Apply the store's caps before parsing so broad selectors cannot be reduced to a valid secret.
            text = generated.normalize_recovery(text)
            if kind == "otp":
                value, shape = secret_shapes.parse_otp(text, totp=totp)
            elif kind == "codes":
                codes, shape = secret_shapes.parse_codes(text)
                value = "\n".join(codes)
            elif kind == "phrase":
                value, shape = secret_shapes.parse_phrase(text)
            else:
                value = text
                shape = secret_shapes.Shape("block", len(text.splitlines()), 0, "words")
            with db.get_db(config.db_path) as database:
                database.execute("BEGIN IMMEDIATE")
                if kind == "otp":
                    seed_name = generated.set_otp(database, user_id, name, value, actor=f"task:{self.task_id}")
                    replaced = False
                else:
                    _, _, replaced = generated.set_recovery(database, user_id, name, value,
                                                            fmt=kind, actor=f"task:{self.task_id}")
                audit.record(database, user_id, action="capture", actor=f"task:{self.task_id}", name=name,
                             detail={"kind": kind, "count": shape.count, "source": source, "replaced": replaced})
        except (generated.GeneratedCredentialError, secret_shapes.ShapeError) as exc:
            refuse(exc.reason)
            return
        if kind != "otp":
            self._captured_codes_this_attempt.pop(name, None)
        if kind == "codes" and source in ("page", "download"):
            from istota.credentials.broker.bindings import get_binding
            host = request.get("host")
            with db.get_db(config.db_path) as database:
                hosts = (get_binding(database, user_id, name) or {}).get("hosts", [])
            if isinstance(host, str) and host in hosts:
                self._captured_codes_this_attempt[name] = host
        if kind == "otp":
            self.vault_credentials[seed_name] = value
            if name in self._created_names:
                self._created_names.add(seed_name)
        logger.info("vault_secret_capture task_id=%s name=%s kind=%s count=%d replaced=%s",
                    self.task_id, label_for_display(name), kind, shape.count, replaced)
        try:
            with db.get_db(config.db_path) as database:
                prefix = "vault-otp-set" if kind == "otp" else f"vault-recovery-{'replaced' if replaced else 'saved'}"
                title = (f"Istota added two-factor to {name}" if kind == "otp" else
                         f"Istota {'replaced the' if replaced else 'saved'} recovery codes for {name}")
                raised = task_alert.write(
                    database, user_id, dedup_key=f"{prefix}:{task_alert._slug(name, limit=64)}",
                    title=title, body="The secret was saved in Istota. Recovery codes are available in Settings, Credentials.",
                    severity="warning", actionable=True,
                    params={"task_id": self.task_id, "status": "vault_otp_set" if kind == "otp" else "vault_recovery_set"})
            if raised is not None:
                deliver_pending(config, [raised])
        except Exception:
            logger.warning("vault_secret_capture task_id=%s: notice could not be sent", self.task_id)
        if legacy == "otp":
            reply = {"name": name, "otp": True}
        elif legacy == "recovery":
            reply = {"name": name, "count": shape.count, "replaced": replaced}
        else:
            reply = {"name": name, "kind": kind, "shape": {"count": shape.count, "length": shape.length,
                                                          "charset": shape.charset}, "replaced": replaced}
        self._send_response(conn, reply)

    def _read_refusal(self, names) -> tuple[str, str] | None:
        """The first of these stored fields this task has no access to, and why. A read
        follows access as a placeholder does, on either channel. Off with the broker."""
        if self.config is None or not self.config.security.credential_broker.enabled:
            return None
        for name in names:
            if name not in self._created_names and (reason := self._skill_grant_refusal(name)):
                return name, reason
        return None

    def _skill_grant_refusal(self, name: str) -> str | None:
        """Live grant check for reading a value; fails closed."""
        if not self.user_id or not self.task_id:
            return "credential_not_granted"
        from istota import db
        from istota.credentials.broker.grants import check_credential_use
        try:
            with db.get_db(self.config.db_path) as database:
                return check_credential_use(database, int(self.task_id), self.user_id, name)
        except Exception:
            logger.warning("skill grant check failed task_id=%s", self.task_id, exc_info=True)
            return "credential_not_granted"

    def _needs_approval(self, database) -> bool:
        """Whether this task holds a credential only by approval of its assignment or job
        (#1391). Fails closed. Off with the broker, as every other access rule is."""
        if not (self.config and self.config.security.credential_broker.enabled
                and self.user_id and self.task_id):
            return False
        from istota.credentials.broker.grants import needs_approval
        try:
            return needs_approval(database, int(self.task_id), self.user_id)
        except Exception:
            logger.warning("approval check failed task_id=%s", self.task_id, exc_info=True)
            return True

    def _credential_subject(self) -> str | None:
        """The assignment or job this task may ask for a credential as, or None."""
        if not (self.config and self.config.security.credential_broker.enabled
                and self.user_id and self.task_id):
            return None
        from istota import db
        from istota.rooms import egress
        with db.get_db(self.config.db_path) as database:
            task = db.get_task(database, int(self.task_id))
            if task is None or task.user_id != self.user_id:
                return None
            return egress.credential_subject(database, task)

    def _credential_of(self, name: str) -> str:
        """The credential a stored field belongs to, or ``name`` where it is none.
        Approval is per credential, so a field's own name could never be approved."""
        from istota import db
        from istota.credentials.broker.bindings import credential_name
        with db.get_db(self.config.db_path) as database:
            return credential_name(database, self.user_id, name)

    def _file_access_request(self, name: str, credential: str) -> bool:
        """Leave a request for ``credential`` in the task's log, read once it ends. Bounded,
        since a task a page steers could name anything, and by the ``name`` it asked with:
        a limit counted in credentials would tell which names are one. True if in bounds."""
        with self._access_requests_lock:
            if name not in self._access_requests:
                if len(self._access_requests) >= MAX_ACCESS_REQUESTS:
                    return False
                self._access_requests.add(name)
                if VAULT_NAME_RE.fullmatch(credential):
                    append_refusal(
                        self.base_env.get(EGRESS_LOG_VAR), "credential", f"credential:{credential}")
        return True

    def _ask_for_refused(self, name: str) -> None:
        """A credential a wake or a room-less job was refused is one it needs, so its
        owner is asked. Never raises: the refusal stands whatever happens here."""
        try:
            if self._credential_subject() is None:
                return
            # A refused read of a second field is no second request against the limit.
            credential = self._credential_of(name)
            self._file_access_request(credential, credential)
        except Exception as exc:
            logger.warning("credential request not filed task_id=%s: %s",
                           self.task_id, type(exc).__name__)

    def _serve_vault_access_request(self, conn: socket.socket, request: dict) -> None:
        """Ask the owner for one credential for this assignment or job (#1391).

        Carries a name and never a value, and grants nothing. The answer is the same
        whether the name exists or not, and says nothing about it: a field's name is
        filed as its credential, and answered as it was asked.
        """
        name = request.get("name")
        reason = message = ""
        if not isinstance(name, str) or not VAULT_NAME_RE.fullmatch(name):
            reason, message = "invalid_credential_request", "Name one credential, such as portal_token"
        else:
            try:
                subject = self._credential_subject()
                credential = self._credential_of(name) if subject is not None else name
            except Exception as exc:
                logger.warning("vault_access_request task_id=%s: %s", self.task_id, type(exc).__name__)
                subject = None
            if subject is None:
                reason, message = "not_requestable", (
                    "Only an assignment's wake or a scheduled job without a room asks for a "
                    "credential this way, and not from a subtask")
            elif not self._file_access_request(name, credential):
                reason, message = "access_request_limit", (
                    f"This run already asked for {MAX_ACCESS_REQUESTS} credentials")
        logger.info("vault_access_request task_id=%s reason=%s", self.task_id, reason or "recorded")
        if reason:
            self._send_response(conn, {"error": f"{message} ({reason})", "reason": reason})
            return
        self._send_response(conn, {"name": name, "requested": True})

    def _refuse_brokered_credential(
        self, conn: socket.socket, name: str, request_type: str, mode: str,
    ) -> bool:
        """Audit a public value read, or refuse it when reveal enforcement is on."""
        enforce = bool(self.config and self.config.security.credential_broker.reveal_enforced)
        label = label_for_display(name)
        logger.warning(
            "credential_reveal task_id=%s type=%s name=%s mode=%s "
            "action=%s reason=credential_brokered",
            self.task_id, request_type, label, mode,
            "refused" if enforce else "would_refuse",
        )
        if not enforce:
            return False
        self._send_response(conn, {
            "error": "Credential is brokered; use a placeholder or a host-side skill (credential_brokered)",
            "reason": "credential_brokered", "name": label,
        })
        return True

    def _serve_vault_credential(
        self, conn: socket.socket, request: dict, *, trusted_skill: bool = False,
    ) -> None:
        """One shared credential, by name, under the per-attempt cap.

        Order is load-bearing: charge, then the limit, then presence. A refusal
        past the cap must be identical for a present and an absent name, or the
        cap itself becomes the enumeration oracle it exists to close — which is
        also why it names no credential at all.
        """
        name = str(request.get("name", ""))
        # Coerced like `name`, and for a sharper reason than tidiness: `in` on
        # a frozenset hashes its left operand, so an unhashable `mode` off the
        # socket — a list, a dict — would raise `TypeError` here, past the
        # charge and past the log line. The outer handler then answers nothing
        # at all, so a malformed request would be the one shape that is neither
        # counted against the cap nor recorded in the audit trail.
        # Only the private endpoint supplies this flag. A request's mode is
        # still just an audit label on the model-facing socket.
        mode = "skill" if trusted_skill else str(request.get("mode", ""))
        if mode not in VAULT_MODES:
            mode = VAULT_MODE_DEFAULT
        # Bounded and flattened before it reaches a log line. The name came off
        # a socket any process in the sandbox can speak to, so it is
        # attacker-chosen outright rather than merely KDBX-sourced, and an
        # unflattened one can forge a record in the daemon's own log.
        label = label_for_display(name)

        count, within = self._spend_vault_fetch(trusted_skill, "vault_credential", name)
        if not within:
            self._refuse_fetch_limit(conn, "vault_credential", count)
            return

        if name not in self.vault_credentials:
            logger.warning(
                "proxy_rejected task_id=%s type=vault_credential name=%s "
                "mode=%s reason=vault_credential_not_present",
                self.task_id, label, mode,
            )
            self._send_response(conn, {
                "error": f"No shared credential named {label!r}",
                "reason": "vault_credential_not_present",
                "name": label,
            })
            return

        from istota import db
        from istota.credentials import store as secrets_store
        from istota.credentials.broker.bindings import daemon_only_refusal, get_binding

        user_id = self.user_id or ""
        live = self.config is not None and bool(user_id)
        with db.get_db(self.config.db_path) if live else nullcontext(None) as database:
            if database is not None:
                # The kind must describe the value returned, including across a
                # concurrent rotation from a plain field to a seed.
                database.execute("BEGIN IMMEDIATE")
                refusal = daemon_only_refusal(database, self.user_id, name)
                if refusal:
                    self._send_response(conn, {
                        "error": _DAEMON_ONLY_MESSAGES[refusal] + f" ({refusal})",
                        "reason": refusal, "name": label,
                    })
                    return
            denied = self._read_refusal([name])
            # Access could not help with a value nobody may read, so that is said first,
            # except where the refusal files a request for approval (#1391).
            if not trusted_skill and not (denied and self._needs_approval(database)):
                metadata = get_binding(database, self.user_id, name) if live else None
                if not (metadata or {}).get("revealable") and self._refuse_brokered_credential(
                    conn, name, "vault_credential", mode,
                ):
                    return
            if denied:
                _, reason = denied
                logger.warning(
                    "proxy_rejected task_id=%s type=vault_credential name=%s "
                    "mode=%s reason=%s", self.task_id, label, mode, reason,
                )
                self._ask_for_refused(name)
                self._send_response(conn, {
                    "error": f"Credential {label!r} is not granted to this task ({reason})",
                    "reason": reason, "name": label,
                })
                return

            reply: dict[str, object] = {"value": self.vault_credentials[name], "bound_hosts": []}
            if database is not None:
                stored = secrets_store.get_secret(
                    self.config.db_path, user_id, "vault_entries", name,
                    binding=True, connection=database,
                )
                if stored is None:
                    self._send_response(conn, {"error": "Credential no longer available",
                                               "reason": "vault_credential_not_present"})
                    return
                reply = stored

        logger.log(
            logging.INFO if mode in ("skill", "inject") else logging.WARNING,
            "vault_credential task_id=%s name=%s mode=%s count=%d",
            self.task_id, label, mode, count,
        )
        if request.get("binding") is not True:
            reply.pop("bound_hosts", None)
        self._mark_vault_served(trusted_skill, "vault_credential", name)
        self._send_response(conn, reply)

    def _serve_vault_otp(self, conn: socket.socket, request: dict) -> None:
        """Compute a bound code for a private skill read; never return the seed."""
        name = str(request.get("name", ""))
        count, within = self._spend_vault_fetch(True, "vault_otp", name)
        if not within:
            self._refuse_fetch_limit(conn, "vault_otp", count)
            return
        label = label_for_display(name)

        def refuse(reason: str, message: str | None = None) -> None:
            logger.warning(
                "proxy_rejected task_id=%s type=vault_otp name=%s reason=%s",
                self.task_id, label, reason,
            )
            self._send_response(conn, {"error": message or f"OTP credential refused ({reason})",
                                       "reason": reason})

        # An unknown name answers as `vault_credential` does, so a misspelling
        # never reads as "this entry has no OTP", which invites `otp-set`.
        def not_present(message: str | None = None) -> None:
            refuse("vault_credential_not_present",
                   message or f"No shared credential named {label!r}")

        if not name or self.config is None or not self.user_id:
            not_present()
            return
        from istota import db
        from istota.credentials import store as secrets_store
        from istota.credentials.broker.bindings import (
            credential_groups, credential_name, get_binding, is_otp_seed,
        )
        from istota.lib.totp import TotpError, code_at, parse_otpauth, window

        with db.get_db(self.config.db_path) as database:
            # Membership, kind and the live value must describe the same seed.
            database.execute("BEGIN IMMEDIATE")
            if name in self.vault_credentials and is_otp_seed(database, self.user_id, name):
                seed_name = name
            else:
                group = credential_groups(database, self.user_id).get(name, [])
                members = [member for member in group if member in self.vault_credentials]
                # The snapshot can outlive the row: a sync mid-attempt deletes it.
                if not members and (name not in self.vault_credentials
                                    or get_binding(database, self.user_id, name) is None):
                    not_present()
                    return
                seeds = [member for member in group
                         if (get_binding(database, self.user_id, member) or {}).get("kind") == "totp"]
                if not seeds:
                    refuse("credential_has_no_otp")
                    return
                # A seed this task's snapshot lacks is not the entry having no
                # OTP, which invites a second enrollment (ISSUE-685). The entry
                # is already shared, and `list` shows the member and its grant.
                seeds = [member for member in seeds if member in self.vault_credentials]
                if not seeds:
                    refuse("credential_otp_not_granted",
                           f"Credential {label!r} has a two-factor field that is not shared "
                           "with this task; the user can grant it in Settings, Credentials "
                           "(credential_otp_not_granted)")
                    return
                if len(seeds) > 1:
                    refuse("credential_otp_ambiguous",
                           f"Credential {label!r} has more than one OTP field; pass the OTP "
                           "field name from istota-credential list (credential_otp_ambiguous)")
                    return
                seed_name = seeds[0]
            owner = credential_name(database, self.user_id, seed_name)
            if (self.config.security.credential_broker.enabled
                    and seed_name not in self._created_names):
                reason = self._skill_grant_refusal(seed_name)
                if reason:
                    self._ask_for_refused(seed_name)
                    refuse(reason)
                    return
            if (get_binding(database, self.user_id, seed_name) or {}).get("kind") != "totp":
                refuse("credential_otp_unusable")
                return
            seed = secrets_store.get_secret(
                self.config.db_path, self.user_id, "vault_entries", seed_name,
                binding=True, connection=database,
            )
            if seed is None:
                not_present("Credential no longer available")
                return
            hosts = seed["bound_hosts"]
            if not hosts:
                refuse("credential_unbound")
                return
            try:
                params = parse_otpauth(seed["value"])
            except TotpError as exc:
                logger.warning("credential_otp_unusable code=%s", exc.code)
                refuse("credential_otp_unusable")
                return

        now = time()
        _, end = window(params, now)
        if end - now < OTP_MIN_REMAINING_SECONDS:
            sleep(end - now)
            now = time()
            _, end = window(params, now)
        code = code_at(params, now)
        logger.info("credential_otp name=%s", label_for_display(owner))
        self._mark_vault_served(True, "vault_otp", name)
        self._send_response(conn, {"code": code, "expires_at": end, "bound_hosts": hosts})

    def _serve_vault_entry(
        self, conn: socket.socket, request: dict, *, trusted_skill: bool = False,
    ) -> None:
        """Every field of one vault entry, charged once against the cap.

        The per-field read charges a login, its password and its URL as three
        fetches; this charges the entry once, so for an entry read the budget
        counts credentials rather than fields. Every rule that read applies to
        one field applies here to each member, and one refusal refuses the
        whole entry: a field the per-field path would withhold must not come
        back through this one. Same order as there: charge, limit, presence.

        Membership is the vault parser's (`credential_groups`), never a name
        suffix, and only members in this task's snapshot are read, so a
        withheld namespace has no entries at all.
        """
        name = str(request.get("name", ""))
        mode = "skill" if trusted_skill else str(request.get("mode", ""))
        if mode not in VAULT_MODES:
            mode = VAULT_MODE_DEFAULT
        label = label_for_display(name)

        count, within = self._spend_vault_fetch(trusted_skill, "vault_entry", name)
        if not within:
            self._refuse_fetch_limit(conn, "vault_entry", count)
            return

        def refuse(reason: str, message: str, *, named: bool = True) -> None:
            logger.warning(
                "proxy_rejected task_id=%s type=vault_entry name=%s mode=%s reason=%s",
                self.task_id, label, mode, reason,
            )
            reply = {"error": message, "reason": reason}
            if named:
                reply["name"] = label
            self._send_response(conn, reply)

        def not_present() -> None:
            refuse("vault_credential_not_present", f"No shared credential named {label!r}")

        if not name or self.config is None or not self.user_id:
            not_present()
            return
        from istota import db
        from istota.credentials import store as secrets_store
        from istota.credentials.broker.bindings import credential_groups, get_binding, get_entry_binding, is_otp_seed

        with db.get_db(self.config.db_path) as database:
            members = [m for m in credential_groups(database, self.user_id).get(name, [])
                       if m in self.vault_credentials]
        if not members:
            not_present()
            return

        with db.get_db(self.config.db_path) as database:
            # Kind, permission, values and hosts come from one view.
            database.execute("BEGIN IMMEDIATE")
            seeds = {m for m in members if is_otp_seed(database, self.user_id, m)}
            members = [m for m in members if m not in seeds]
            has_otp = any((get_binding(database, self.user_id, m) or {}).get("kind") == "totp"
                          for m in seeds)
            denied = self._read_refusal(members)
            if not trusted_skill and not (denied and self._needs_approval(database)):
                hidden = [m for m in members
                          if not (get_binding(database, self.user_id, m) or {}).get("revealable")]
                if hidden and self._refuse_brokered_credential(conn, name, "vault_entry", mode):
                    return
            if denied:
                member, reason = denied
                self._ask_for_refused(member)
                refuse(reason, f"Credential {label!r} is not granted to this task ({reason})")
                return
            values = {}
            for member in members:
                value = secrets_store.get_secret(
                    self.config.db_path, self.user_id, "vault_entries", member,
                    connection=database,
                )
                if value is None:
                    refuse("vault_credential_not_present", "Credential no longer available",
                           named=False)
                    return
                values[member] = value
            hosts = (get_entry_binding(database, self.user_id, name) or {}).get("hosts", [])

        logger.log(
            logging.INFO if mode in ("skill", "inject") else logging.WARNING,
            "vault_entry task_id=%s name=%s mode=%s fields=%d count=%d",
            self.task_id, label, mode, len(values), count,
        )
        reply = {"fields": entry_fields(name, values), "bound_hosts": hosts}
        if has_otp:
            reply["otp"] = True
        self._mark_vault_served(trusted_skill, "vault_entry", name)
        self._send_response(conn, reply)

    @staticmethod
    def _recv_all(conn: socket.socket) -> str:
        """Read until newline (protocol delimiter), bounded in size and time."""
        chunks = []
        total = 0
        values = _ValueCounter()
        deadline = monotonic() + REQUEST_DEADLINE_SECONDS
        while True:
            try:
                arm_until(conn, deadline)
                chunk = conn.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_REQUEST_BYTES or values.feed(chunk) > MAX_REQUEST_VALUES:
                raise _RequestTooLarge()
            if b"\n" in chunk:
                break
        return b"".join(chunks).decode("utf-8", errors="replace").strip()

    @staticmethod
    def _send_response(conn: socket.socket, response: dict) -> None:
        """Send JSON response terminated by newline."""
        data = json.dumps(response) + "\n"
        conn.sendall(data.encode("utf-8"))
