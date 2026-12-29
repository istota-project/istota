"""Devbox credential proxy daemon.

Listens on one Unix socket per devbox user and answers structured requests
for git credentials and forge tokens. The protocol is in
``src/istota/devbox/proxy_protocol.py``.

Four actions: ``ping``, ``git_credential`` (get/store/erase), ``forge_token``
and ``commit_identity``. The daemon makes no outbound requests of its own.

**Who a caller is, is which socket it reached.** Each listener is bound for
one user and answers as that user, fixed when it is bound; nothing in a
request selects a user. User U's socket is in the volume ``devbox-cred-U``,
which only U's devbox and the istota container mount, and no task sandbox
binds any credential socket directory. The proxy used to authenticate each
peer with ``docker container inspect`` and a ``/proc/<pid>/cgroup``
comparison, which needs the Docker socket and the host's PID namespace; the
istota container has neither, and giving it both would hand the daemon root
of the VM. The other process that can reach the socket is the daemon itself,
which holds the tokens already. The one-deployment-shape spec's Decisions section records the reasoning.

In the istota container the scheduler starts every user's listener on its
own event loop (``start_in_daemon``). The bare-metal role still runs one
process per user (``python -m istota.devbox.proxy --user U``) until that
shape is retired; with the peer check gone, its socket is guarded by the
directory and socket modes alone.

``forge_token`` replaced the ``gitlab_api`` / ``github_api`` actions,
which had the proxy make the REST call itself against an endpoint
allowlist. That allowlist could not describe what a real ``gh``
invocation does (``gh pr create`` is several calls, ``gh pr checks``
paginates), so the container now runs the real ``gh`` / ``glab`` / ``tea`` behind
``forge_cli.py`` and asks here only for the token.

**A devbox gets no forge credential unless ``[devbox] forge_users`` names its
user** (#887). Both token-bearing actions return the raw value and any process
in the box can write to this socket, so a build script or a dependency's install
hook could take the token away. A task's own ``git`` and forge CLIs run in
the sandbox behind the credential broker and are unaffected; builds are what
reach the devbox. Naming a user accepts that their box can read the token, and
the boundary left for them is its scope.

The tokens are the user's own Git accounts (``credentials/forge_accounts.py``),
an admin or not, with or without the ``develop`` permission, and never the
operator's. They are read for each connection, so a change on the Connections
page needs no restart. The process needs ``ISTOTA_SECRET_KEY`` for that.

``commit_identity`` gives the name and email for the user's commits. It is no
secret and does not ask ``forge_users``: the rule is a task's own, that the user
may do development.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
import urllib.parse
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any

from istota.credentials.forge_accounts import (
    CommitIdentity,
    commit_identity,
    load_accounts,
    with_forge_accounts,
)
from istota.devbox.proxy_protocol import (
    ACTION_COMMIT_IDENTITY,
    ACTION_FORGE_TOKEN,
    ACTION_GIT_CREDENTIAL,
    ACTION_PING,
    ERR_BAD_REQUEST,
    ERR_FORGE_NOT_GRANTED,
    ERR_FORGE_TRANSPORT,
    ERR_INTERNAL,
    ERR_NO_TOKEN,
    ERR_UNKNOWN_ACTION,
    ERR_UNKNOWN_PROVIDER,
    MAX_REQUEST_BYTES,
    ProtocolError,
    decode_request,
    encode_error,
    encode_response,
)
from istota.lib.https_endpoint import https_host_port
from istota.sandbox.developer_scope import Owner, developer_scope
from istota.sandbox.forge_cli import FORGES

logger = logging.getLogger("istota.devbox.proxy")
audit_logger = logging.getLogger("istota.devbox.proxy.audit")
# Detach the audit logger from root so the journal handler on the
# regular module logger doesn't double up; we still emit at INFO level
# so a configured file handler picks lines up.
audit_logger.propagate = True
audit_logger.setLevel(logging.INFO)

_PROVIDERS = tuple(sorted(forge.name for forge in FORGES))


@dataclass(frozen=True)
class DevboxProxyContext:
    """What one connection is answered from, made by :func:`build_context`.

    No HTTP client and no timeout: since ``forge_token`` replaced the two
    REST actions the daemon answers every request out of these fields and
    never leaves the host.
    """

    user_id: str
    gitlab_token: str
    github_token: str
    gitlab_url: str
    github_url: str
    gitea_token: str
    gitea_url: str
    forge_granted: bool = True
    # Read when it is asked for, so that no other action opens the database for it.
    load_identity: Callable[[], Awaitable[CommitIdentity | None]] | None = None

    @property
    def providers(self) -> list[str]:
        return [name for name in _PROVIDERS if self.token(name)]

    def token(self, provider: str) -> str:
        return getattr(self, f"{provider}_token")

    def url(self, provider: str) -> str:
        """The forge's address, empty when nobody set one."""
        return getattr(self, f"{provider}_url")


# ---- Audit logging ---------------------------------------------------------


def configure_audit_log(path: str | None) -> logging.Handler | None:
    """Attach a FileHandler to the audit logger when ``path`` is set.

    Idempotent — call it once at daemon startup. Returns the added
    handler (or ``None`` if no file logging was requested) so callers
    that need clean teardown (tests) can remove it.
    """
    if not path:
        return None
    handler = logging.FileHandler(path)
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    handler.setLevel(logging.INFO)
    audit_logger.addHandler(handler)
    return handler


def _audit(
    *,
    user_id: str,
    action: str,
    result: str,
    dur_ms: int,
    **extra: Any,
) -> None:
    """Emit one structured audit line in key=value form.

    Values that are not plain are single-quoted and escaped by
    ``_audit_value``; anything ``None`` is dropped, which keeps the line
    compact. Q3 of the spec's open questions resolved on 2026-05-15:
    key-value text in both the journal and the optional file sink.
    """
    parts = [
        f"user={user_id}",
        f"action={action}",
        f"result={result}",
        f"dur_ms={dur_ms}",
    ]
    for key, value in extra.items():
        if value is None:
            continue
        parts.append(f"{key}={_audit_value(value)}")
    audit_logger.info("devbox_proxy " + " ".join(parts))


# Characters that may appear in an audit value unquoted. An allowlist rather
# than a denylist because several of these values are caller-controlled — the
# git-credential ``host`` field and ``forge_token``'s ``provider`` both come
# straight off the wire. The previous denylist (space, ``=``, quote,
# backslash) let a newline through unquoted, which forges a whole second
# audit line: one request writing ``result=ok`` for a call that never
# happened. Common host and provider spellings stay unquoted, so existing
# log lines are unchanged.
_AUDIT_SAFE_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789"
    "._-/:@+,"
)

# Caller-controlled values are truncated before they reach the log. Without
# this a 16 MiB ``provider`` string (the wire cap) becomes a 16 MiB log line.
_AUDIT_MAX_VALUE_CHARS = 200


def _audit_value(value: Any) -> str:
    """Render one audit value, quoted and escaped when it isn't plain."""
    s = str(value)
    if len(s) > _AUDIT_MAX_VALUE_CHARS:
        s = s[:_AUDIT_MAX_VALUE_CHARS] + "…truncated"
    if s and all(c in _AUDIT_SAFE_CHARS for c in s):
        return s
    # Backslash first, else an escape inserted below gets escaped again.
    escaped = (
        s.replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    # Anything else non-printable (NUL, other control bytes) would still
    # break a line-oriented parser; render it as an escape too. Above 0xFF the
    # escape is \uXXXX rather than \xNN: "%02x" is a *minimum* width, so
    # U+2028 (a line separator, and the reason this branch exists) would
    # otherwise render as \x2028, which a parser reads as \x20 followed by a
    # literal "28".
    escaped = "".join(
        c if c.isprintable() or c == " "
        else ("\\x%02x" % ord(c) if ord(c) <= 0xFF else "\\u%04x" % ord(c))
        for c in escaped
    )
    return "'" + escaped + "'"


def _elapsed_ms(start: float) -> int:
    return int((time.perf_counter() - start) * 1000)


# ---- Helpers ---------------------------------------------------------------


def _parse_git_credential_input(raw: str) -> dict[str, str]:
    """Parse git's framed credential-helper stdin into a dict.

    Format is ``key=value\\n`` lines, terminated by an empty line. We're
    lenient about the trailing empty line — git always sends it but we
    don't enforce its presence.
    """
    out: dict[str, str] = {}
    for line in raw.splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            out[key.strip()] = value
    return out


def _provider_for(protocol: str, host: str, ctx: DevboxProxyContext) -> str | None:
    """The forge whose configured URL the request is for, by its `FORGES` name.

    The request matches only the configured URL itself: https, the same host,
    the same port (443 when none is given). git asks this helper for every
    host, so a public fallback would hand a self-hosted token to
    ``gitlab.com``, and an ``http`` request would put it on the wire in the
    clear (ISSUE-1148). The defaults of ``gitlab_url`` and ``github_url``
    already name the public hosts; ``gitea_url`` has none, and an empty URL
    names no ``host:port``. Host case is ignored.

    Where two forges share the address, the one with a token is meant: the
    other can be an operator's address that this user has no account for.
    """
    if protocol != "https" or not host or any(c in host for c in "/?#@\\"):
        return None
    wanted = https_host_port(f"https://{host}")
    if wanted is None:
        return None
    matching = [name for name in _PROVIDERS if wanted == https_host_port(ctx.url(name))]
    for provider in matching:
        if ctx.token(provider):
            return provider
    return matching[0] if matching else None


def _names_a_configured_forge(host: str, ctx: DevboxProxyContext) -> bool:
    """Whether ``host``'s name, port aside, is a configured forge's host name."""
    try:
        name = urllib.parse.urlsplit(f"//{host}").hostname
        forges = {urllib.parse.urlsplit(ctx.url(name)).hostname for name in _PROVIDERS}
    except ValueError:
        return False
    return name is not None and name in forges


def _no_token_error(provider: str, ctx: DevboxProxyContext) -> str:
    if not ctx.forge_granted:
        return encode_error(
            ERR_FORGE_NOT_GRANTED,
            f"this devbox has no {provider} credential: the operator has not "
            f"added {ctx.user_id!r} to [devbox] forge_users",
        )
    return encode_error(
        ERR_NO_TOKEN,
        f"no token for {provider}: {ctx.user_id!r} has no {provider} account that can be "
        "used. They connect one in Settings > Connections",
    )


# ---- Action handlers -------------------------------------------------------


async def handle_ping(request: dict, ctx: DevboxProxyContext) -> str:
    start = time.perf_counter()
    response = encode_response(
        ok=True, user_id=ctx.user_id, providers=ctx.providers,
    )
    _audit(
        user_id=ctx.user_id, action=ACTION_PING,
        result="ok", dur_ms=_elapsed_ms(start),
    )
    return response


async def handle_git_credential(request: dict, ctx: DevboxProxyContext) -> str:
    start = time.perf_counter()
    op = request.get("op", "")

    # store / erase are intentional no-ops. We never persist the token on
    # the container side, and an in-container erase request should never
    # be able to invalidate host-side state.
    if op in ("store", "erase"):
        _audit(
            user_id=ctx.user_id, action=ACTION_GIT_CREDENTIAL,
            result="noop", dur_ms=_elapsed_ms(start), op=op,
        )
        return encode_response(ok=True)

    if op != "get":
        _audit(
            user_id=ctx.user_id, action=ACTION_GIT_CREDENTIAL,
            result="bad_request", dur_ms=_elapsed_ms(start), op=op,
        )
        return encode_error(
            ERR_BAD_REQUEST,
            f"unknown git_credential op: {op!r}",
        )

    raw_input = request.get("input", "") or ""
    fields = _parse_git_credential_input(raw_input)
    host = fields.get("host", "")
    protocol = fields.get("protocol", "")

    provider = _provider_for(protocol, host, ctx)
    if provider is None:
        # Q2 resolution (2026-05-15): cross-host attempts emit a
        # no_token audit line — it's the only signal we have that the
        # agent reached for a third-party host.
        if _names_a_configured_forge(host, ctx):
            _audit(
                user_id=ctx.user_id, action=ACTION_GIT_CREDENTIAL,
                result="forge_transport", dur_ms=_elapsed_ms(start),
                op="get", host=host, protocol=protocol,
            )
            return encode_error(
                ERR_FORGE_TRANSPORT,
                f"no token for {protocol or '?'}://{host}: a forge token goes "
                "only to its configured URL, over https and on the same port",
            )
        _audit(
            user_id=ctx.user_id, action=ACTION_GIT_CREDENTIAL,
            result="no_token", dur_ms=_elapsed_ms(start),
            op="get", host=host, protocol=protocol,
        )
        return encode_error(
            ERR_NO_TOKEN,
            f"no token configured for host {host!r}",
        )

    token = ctx.token(provider)
    if not token:
        _audit(
            user_id=ctx.user_id, action=ACTION_GIT_CREDENTIAL,
            result="no_token", dur_ms=_elapsed_ms(start),
            op="get", host=host, provider=provider,
        )
        return _no_token_error(provider, ctx)

    stdout = (
        f"protocol={protocol}\n"
        f"host={host}\n"
        f"username=x-access-token\n"
        f"password={token}\n"
    )
    _audit(
        user_id=ctx.user_id, action=ACTION_GIT_CREDENTIAL,
        result="ok", dur_ms=_elapsed_ms(start),
        op="get", host=host, provider=provider,
    )
    return encode_response(ok=True, stdout=stdout)


async def handle_forge_token(request: dict, ctx: DevboxProxyContext) -> str:
    """Hand the in-container forge CLI wrapper its token.

    The wrapper (``src/istota/sandbox/forge_cli.py``, vendored into the image)
    sends ``{"action": "forge_token", "provider": <a FORGES name>}`` and
    execs the real binary with the token in its environment. There is no
    policy check here: the policy is the wrapper's, read from a root-owned
    file in the image, and re-deciding it on this side would mean parsing
    an argv the proxy never sees.

    The account's URL rides along with the token. The devbox image is built
    once and shared by every user, so its baked policy cannot name a user's
    server; without this the wrapper leaves ``GITLAB_HOST`` unset and
    glab sends a self-hosted token to gitlab.com. This daemon is per-user and
    already hands over the token, so it is the right place to answer from.

    The audit line records the provider and never the token.
    """
    start = time.perf_counter()
    provider = str(request.get("provider") or "").strip().lower()

    if provider not in _PROVIDERS:
        _audit(
            user_id=ctx.user_id, action=ACTION_FORGE_TOKEN,
            result="unknown_provider", dur_ms=_elapsed_ms(start),
            provider=provider or "(missing)",
        )
        return encode_error(
            ERR_UNKNOWN_PROVIDER,
            f"unknown forge provider {provider!r} — expected "
            f"{', '.join(map(repr, _PROVIDERS[:-1]))} or {_PROVIDERS[-1]!r}",
        )

    token = ctx.token(provider)
    if not token:
        _audit(
            user_id=ctx.user_id, action=ACTION_FORGE_TOKEN,
            result="no_token", dur_ms=_elapsed_ms(start), provider=provider,
        )
        return _no_token_error(provider, ctx)

    _audit(
        user_id=ctx.user_id, action=ACTION_FORGE_TOKEN,
        result="ok", dur_ms=_elapsed_ms(start), provider=provider,
    )
    return encode_response(ok=True, token=token, url=ctx.url(provider))


async def handle_commit_identity(request: dict, ctx: DevboxProxyContext) -> str:
    """The name and email for the user's commits, both empty when there are none.

    The audit line says only whether there were.
    """
    start = time.perf_counter()
    identity = await ctx.load_identity() if ctx.load_identity else None
    _audit(
        user_id=ctx.user_id, action=ACTION_COMMIT_IDENTITY,
        result="ok" if identity else "none", dur_ms=_elapsed_ms(start),
    )
    if identity is None:
        return encode_response(ok=True, name="", email="")
    return encode_response(ok=True, name=identity.name, email=identity.email)


# ---- Connection dispatch ---------------------------------------------------


_ACTION_HANDLERS = {
    ACTION_PING: handle_ping,
    ACTION_GIT_CREDENTIAL: handle_git_credential,
    ACTION_FORGE_TOKEN: handle_forge_token,
    ACTION_COMMIT_IDENTITY: handle_commit_identity,
}

# Actions this daemon used to answer, kept only as a diagnosis.
#
# The deployment's auto-update path resets to main and restarts the daemon on a
# short cron; it does not rebuild the devbox image, which Ansible does. So
# between this landing and the next Ansible run, a *running* container still
# holds the old curated shims and sends these two names at a daemon that no
# longer has handlers for them. Without this the operator gets a bare
# `unknown_action` and a journal that says nothing happened at all — the shape
# the spec split Stage 2 to avoid, arriving on the devbox path instead.
#
# Delete once no deployed image can still send them.
_RETIRED_ACTIONS = {
    "gitlab_api": "glab",
    "github_api": "gh",
}


# Per-daemon connection cap. asyncio.start_unix_server has no built-in
# concurrency limit, and each in-flight connection can carry up to
# MAX_REQUEST_BYTES (16 MiB) buffered in the StreamReader. A loop of
# fast-open + slow-read connections from inside the container would
# otherwise grow memory linearly. 32 is plenty for the legitimate
# workload (one container, sequential git operations + the occasional
# fan-out from the shims).
MAX_CONCURRENT_CONNECTIONS: int = 32

# The accounts are read on the daemon's shared thread pool, and decrypting one
# is deliberately slow, so one devbox gets a few reads at a time. A read ends by
# itself at the lock wait; the limit is what a connection waits, turn included,
# so a database that does not answer cannot keep every connection.
MAX_CONCURRENT_READS: int = 4
CONTEXT_TIMEOUT_SECONDS: float = 5.0
_DB_LOCK_WAIT_MS = 2000


async def handle_connection(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    ctx: DevboxProxyContext,
) -> None:
    """Read one request, dispatch, write one response, close.

    Errors at any layer collapse into the canonical structured envelope —
    the client always sees JSON. There is no peer check: ``ctx`` is for the
    listener's user, so a caller is whoever this socket's user is.
    """
    try:
        try:
            line_bytes = await asyncio.wait_for(reader.readline(), timeout=5)
        except (asyncio.LimitOverrunError, ValueError, asyncio.TimeoutError):
            # Single-line payload exceeded the StreamReader limit
            # (MAX_REQUEST_BYTES + 4096). Same outcome as the protocol-
            # layer cap — fail with bad_request.
            await _write_line(
                writer, encode_error(ERR_BAD_REQUEST, "request too large or timed out"),
            )
            return
        if not line_bytes:
            return

        try:
            request = decode_request(line_bytes.decode("utf-8", errors="replace"))
        except ProtocolError as e:
            await _write_line(writer, encode_error(e.code, e.message))
            return

        action = request.get("action")
        handler = _ACTION_HANDLERS.get(action)
        if handler is None:
            start = time.perf_counter()
            retired = _RETIRED_ACTIONS.get(action)
            if retired:
                message = (
                    f"the {action!r} action is retired — this devbox image is "
                    f"older than the daemon. Rebuild it (run the Ansible role) "
                    f"so the container gets the real {retired!r} behind the "
                    f"forge wrapper."
                )
            else:
                message = f"unknown action: {action!r}"
            # Audited, unlike the other early returns on this path: these two
            # names are what an un-rebuilt image sends, and a silent rejection
            # is indistinguishable from the proxy never being reached.
            _audit(
                user_id=ctx.user_id, action="unknown",
                result="retired_action" if retired else "unknown_action",
                dur_ms=_elapsed_ms(start), requested=action,
            )
            await _write_line(writer, encode_error(ERR_UNKNOWN_ACTION, message))
            return

        response_line = await handler(request, ctx)
        await _write_line(writer, response_line)
    except Exception:
        logger.exception("devbox_proxy connection error")
        try:
            await _write_line(writer, encode_error(ERR_INTERNAL, "internal proxy error"))
        except Exception:
            pass
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


async def _write_line(writer: asyncio.StreamWriter, line: str) -> None:
    writer.write(line.encode("utf-8"))
    await writer.drain()


# ---- Daemon entry point ----------------------------------------------------


def _may_have_accounts(user_id: str, config) -> bool:
    return user_id in config.devbox.forge_users


def _context(user_id: str, config, accounts) -> DevboxProxyContext:
    dev = with_forge_accounts(config, accounts).developer
    return DevboxProxyContext(
        user_id=user_id,
        gitlab_token=dev.gitlab_token,
        github_token=dev.github_token,
        forge_granted=_may_have_accounts(user_id, config),
        gitlab_url=dev.gitlab_url,
        github_url=dev.github_url,
        gitea_token=dev.gitea_token,
        gitea_url=dev.gitea_url,
    )


def build_context(user_id: str, config) -> DevboxProxyContext:
    """The context with the user's Git accounts as they are now. Blocks on the database.

    For a user in ``[devbox] forge_users``; :func:`_connection_context` asks first.
    """
    from istota import db

    if not db.database_present(config.db_path):
        return _context(user_id, config, {})
    with db.get_db(config.db_path, busy_timeout_ms=_DB_LOCK_WAIT_MS) as conn:
        accounts = load_accounts(config, Owner("user", user_id), connection=conn)
    return _context(user_id, config, accounts)


async def _connection_context(
    user_id: str, config, reads: asyncio.Semaphore,
) -> DevboxProxyContext:
    """The context for one connection. Without tokens when the accounts cannot be read.

    ``load_accounts`` logs a row or a table it cannot read; this logs the rest.
    """
    if _may_have_accounts(user_id, config):
        try:
            async with asyncio.timeout(CONTEXT_TIMEOUT_SECONDS), reads:
                return await asyncio.to_thread(build_context, user_id, config)
        except Exception as exc:
            logger.error(
                "devbox_proxy could not read the Git accounts, none given user_id=%s error=%s",
                user_id, type(exc).__name__,
            )
    return _context(user_id, config, {})


def read_commit_identity(user_id: str, config) -> CommitIdentity | None:
    """The identity a task of this user commits with. Blocks on the database."""
    from istota import db

    if not db.database_present(config.db_path):
        return None
    with db.get_db(config.db_path, busy_timeout_ms=_DB_LOCK_WAIT_MS) as conn:
        scope = developer_scope(config, conn, user_id)
        return None if scope is None else commit_identity(config, scope.owner, connection=conn)


async def _load_identity(
    user_id: str, config, reads: asyncio.Semaphore,
) -> CommitIdentity | None:
    """The identity now, or None when it cannot be read."""
    try:
        async with asyncio.timeout(CONTEXT_TIMEOUT_SECONDS), reads:
            return await asyncio.to_thread(read_commit_identity, user_id, config)
    except Exception as exc:
        logger.error(
            "devbox_proxy could not read the commit identity, none given user_id=%s error=%s",
            user_id, type(exc).__name__,
        )
        return None


def _socket_dir(config) -> Path:
    return Path(getattr(config.developer, "devbox_proxy_socket_dir", "/var/run/istota"))


def _default_socket_path(user_id: str, config) -> Path:
    """Per-user subdirectory holds the socket.

    Layout: ``{sock_dir}/{user_id}/sock``. The per-user directory is what a
    devbox mounts (the ``devbox-cred-<user>`` volume in the stack, a bind on
    bare metal), never the socket file, so a listener that restarts and
    recreates the socket inode is seen through the same mount. A file mount
    would pin the original inode and break every reconnect after a restart.

    The directory is also the access boundary: devbox alice's mount holds
    alice's socket and nothing else.
    """
    return _socket_dir(config) / user_id / "sock"


@dataclass
class Listener:
    """One user's bound socket."""

    user_id: str
    path: Path
    server: asyncio.AbstractServer


async def _bind(user_id: str, config, sock_path: Path) -> asyncio.AbstractServer:
    """Bind ``sock_path`` for ``user_id`` and return the listening server."""
    # 0o750 explicitly rather than through the umask. The devbox reaches it
    # as the same uid in the stack, and through the istota group on bare
    # metal; nobody else needs to traverse it.
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(sock_path.parent), 0o750)
    except OSError:
        # A test harness may hand over a directory it owns; best-effort.
        pass
    if sock_path.exists() or sock_path.is_symlink():
        sock_path.unlink()

    connection_sem = asyncio.Semaphore(MAX_CONCURRENT_CONNECTIONS)
    reads = asyncio.Semaphore(MAX_CONCURRENT_READS)

    async def _client_callback(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> None:
        # Bound in-flight connections. If we're already at the cap, reply
        # with the structured envelope and close — the client sees a
        # clean ``internal`` rather than a hang.
        if connection_sem.locked():
            try:
                await _write_line(
                    writer,
                    encode_error(ERR_INTERNAL, "proxy at concurrent-connection cap"),
                )
            finally:
                try:
                    writer.close()
                    await writer.wait_closed()
                except Exception:
                    pass
            return
        async with connection_sem:
            ctx = await _connection_context(user_id, config, reads)
            identity = partial(_load_identity, user_id, config, reads)
            await handle_connection(reader, writer, replace(ctx, load_identity=identity))

    # Tighten the umask so start_unix_server() creates the socket inode
    # already at mode 0o660 — closes the window where a fast-reconnecting
    # client could race the chmod and see the default-permission inode.
    # The explicit chmod afterwards is belt-and-suspenders for setups
    # with a wider umask (e.g. test harnesses).
    previous_umask = os.umask(0o117)
    try:
        server = await asyncio.start_unix_server(
            _client_callback,
            path=str(sock_path),
            limit=MAX_REQUEST_BYTES + 4096,
        )
    finally:
        os.umask(previous_umask)
    os.chmod(str(sock_path), 0o660)
    logger.info(
        "devbox_proxy listening user_id=%s socket=%s forge_accounts=%s",
        user_id, sock_path, "own" if _may_have_accounts(user_id, config) else "none",
    )
    return server


def wanted_users(config) -> list[str]:
    """The users the daemon binds a listener for, in config order.

    ``[devbox] users`` names the devboxes the stack runs, so an empty list
    binds nothing.
    """
    from istota.config import devbox_users

    if not getattr(config.developer, "devbox_proxy_enabled", True):
        return []
    return [u for u in devbox_users(config) if isinstance(u, str)]


async def start_listeners(config, users: list[str] | None = None) -> list[Listener]:
    """Bind one listener per user and return them.

    A user id that does not name a child of the socket directory (empty,
    ``..``, absolute, a separator) is refused with a warning rather than
    bound somewhere else.
    """
    from istota.sandbox.user_scope import scoped_user_dir

    audit_log_path = getattr(config.developer, "devbox_proxy_audit_log", "") or ""
    configure_audit_log(audit_log_path or None)
    root = _socket_dir(config)
    listeners: list[Listener] = []
    for user_id in wanted_users(config) if users is None else users:
        user_dir = scoped_user_dir(root, user_id)
        if user_dir is None or "/" in user_id:
            logger.warning(
                "devbox_proxy refusing user_id=%r: it does not name a directory "
                "under %s", user_id, root,
            )
            continue
        sock_path = user_dir / "sock"
        try:
            server = await _bind(user_id, config, sock_path)
        except OSError:
            logger.exception("devbox_proxy could not bind %s", sock_path)
            continue
        listeners.append(Listener(user_id=user_id, path=sock_path, server=server))
    return listeners


async def stop_listeners(listeners: list[Listener]) -> None:
    """Close every listener and remove its socket."""
    for listener in listeners:
        listener.server.close()
        try:
            await asyncio.wait_for(listener.server.wait_closed(), 5)
        except Exception:
            pass
        try:
            listener.path.unlink(missing_ok=True)
        except OSError:
            pass


def start_in_daemon(config) -> bool:
    """Start every wanted listener on the daemon's event loop. Never raises.

    Returns whether any listener is up. The scheduler calls this once at
    start-up, after the persistent loop exists, the way it starts the
    WhatsApp bridge; the runtime's cleanup hook closes them on stop.
    """
    if not wanted_users(config):
        return False
    from istota.async_runtime import get_async_runtime, run_coro

    try:
        listeners = run_coro(start_listeners(config))
    except Exception:
        logger.error("devbox_proxy could not start its listeners", exc_info=True)
        return False
    if not listeners:
        return False
    get_async_runtime().add_cleanup_hook(lambda: stop_listeners(listeners))
    return True


async def serve(
    user_id: str,
    config,
    *,
    socket_path: Path | None = None,
) -> None:
    """Run the devbox proxy daemon for one user (the bare-metal unit).

    Returns when the server is stopped (cancelled). Cleans up the socket
    file on the way out.
    """
    audit_log_path = getattr(config.developer, "devbox_proxy_audit_log", "") or ""
    configure_audit_log(audit_log_path or None)
    sock_path = socket_path or _default_socket_path(user_id, config)
    server = await _bind(user_id, config, sock_path)

    # SIGTERM cleanup: systemd sends SIGTERM on stop. Without an explicit
    # handler asyncio surfaces it as KeyboardInterrupt only on the main
    # thread; cancelling the server task lets the finally-block unlink
    # the socket before the process exits, so we never leave a stale
    # inode that confuses the next start.
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _request_stop() -> None:
        stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request_stop)
        except (NotImplementedError, RuntimeError):
            # Signal handlers aren't supported on every platform (e.g.
            # Windows asyncio); fall through and rely on cancellation.
            pass

    try:
        async with server:
            serve_task = asyncio.create_task(server.serve_forever())
            stop_task = asyncio.create_task(stop_event.wait())
            done, pending = await asyncio.wait(
                {serve_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            for task in done:
                exc = task.exception()
                if exc and not isinstance(exc, asyncio.CancelledError):
                    raise exc
    finally:
        try:
            sock_path.unlink(missing_ok=True)
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    """`python -m istota.devbox.proxy --user <id>` entry point."""
    import argparse

    from istota.config import load_config

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user", required=True, help="user_id this proxy serves")
    parser.add_argument(
        "--config", default=None, help="optional config.toml path override",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    config = load_config(Path(args.config) if args.config else None)
    try:
        asyncio.run(serve(args.user, config))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
