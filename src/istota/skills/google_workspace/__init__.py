"""Google Workspace operations with scoped, private copies of host input files.

The external CLI's argument grammar is not available here. The scanner keeps
its existing classification: absolute paths, traversal, existing relative
names and attached flag values are scoped as reads, or as `EGRESS` under the
`gmail` service, whose file arguments are all mailed out (#1314). Opaque
Google identifiers pass through. Each admitted regular file is copied through
a confined fd, then made read-only. Directory arguments are refused.

Relative input names are interpreted in the user's workspace. Execution uses
a private, non-writable cwd holding only the read-only copies, so an
unrecognized relative output cannot write into that workspace. The copies
are inside it because gws accepts an `--attach` path only under its cwd.
Local output files are unsupported; use stdout. The parent skill launcher
owns the staging directory and removes it after exit or timeout. Keeping
exec lets that parent terminate gws itself.

One verb is the skill's own rather than gws's: `connect-link` (`connect.py`).
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path

from istota.outbound import recipients as outbound_recipients
from istota.outbound.client import OutboundRefused
from istota.sandbox.host_paths import (
    memory_refusal,
    resolve_host_path,
    resolve_in_roots,
    stage_resolved,
    user_workspace_root,
)
from istota.skills._cli import fail
from istota.skills._hostpath import egress_roots

logger = logging.getLogger("istota.skills.google_workspace")


def setup_env(ctx) -> dict[str, str]:
    """Inject GOOGLE_WORKSPACE_CLI_TOKEN from DB, refreshing if expired."""
    from istota import db
    from istota.credentials.google_tokens import access_token_for

    gw_config = getattr(ctx.config, "google_workspace", None)
    if not gw_config or not gw_config.enabled:
        return {}
    with db.get_db(ctx.config.db_path) as conn:
        access_token = access_token_for(conn, ctx.config, ctx.task.user_id)
    if access_token is None:
        return {}

    # No config dir here: `main` gives gws a private one per call (#1059).
    return {"GOOGLE_WORKSPACE_CLI_TOKEN": access_token}


def _is_path_shaped(token: str) -> bool:
    """Whether this token could be naming a host path.

    Four signals, and the last is the only one that touches the filesystem:
    an absolute path, a `~` prefix, a `..` component, or a name that exists
    relative to the process cwd. Deliberately wide in the first three — a
    `..` token is scanned whether or not anything is there today, since it
    names something above the cwd either way.

    Never raises: `token` comes off the model's command line, and a value
    `Path` refuses (an embedded null byte) is not a path this program can be
    handed either.
    """
    if not token:
        return False
    if token.startswith(("/", "~")):
        return True
    try:
        if ".." in Path(token).parts:
            return True
        return Path(token).exists()
    except (OSError, ValueError):
        return False


def _scoped(
    token: str, operation: str, stage=None, *, egress: bool = False,
) -> tuple[str | None, str | None]:
    """The token's resolution, or the refusal. Never the token unchanged."""
    if egress:
        resolved, error = resolve_in_roots(
            Path(token), egress_roots(), writable=False, operation=f"gws {operation}",
        )
        if error is None:
            error = memory_refusal(resolved)
    else:
        resolved, error = resolve_host_path(
            Path(token), writable=False, operation=f"gws {operation}",
        )
    if error is not None:
        return None, error
    if stage is not None:
        try:
            resolved = stage(resolved)
        except OSError:
            return None, "Host file is not a safely readable regular file"
    return str(resolved), None


def _attached_values(token: str) -> list[tuple[str, str, str]]:
    """`(prefix, candidate value, operation)` for each way a token can hold one.

    A path does not have to *be* the token to reach gws. Three spellings put
    one inside it, and a scan that reads only whole tokens passes all three:

    - `--file=/abs/path`, one token that starts with a dash, holds no `..` and
      names nothing relative to the cwd, so gws splits it and we would not.
      Applied to every token rather than only a dashed one, since the split
      costs nothing on a token with no `=` and some CLIs take `key=value`
      positionally.
    - `-f/abs/path`, the short-flag spelling of the same thing, which
      argparse, Click, pflag and cobra all accept. Whether gws does is
      unverified — it is not in this tree — which is the reason to scan it
      rather than the reason not to.
    - `@/abs/path`, the response-file convention. gws 0.22.5 was seen to refuse
      `@file` and `-` as `--json` and `--params`: it parses the value itself as
      JSON and reads no file and no stdin. Its other flags are unverified, and
      this codebase has its own precedent in the `--paste @PATH` form ISSUE-447
      removed from `health`.

    Order is widest-first and every candidate is *tested* before it is used, so
    a token holding no path is returned untouched however many candidates it
    produced.
    """
    out: list[tuple[str, str, str]] = []
    flag, sep, value = token.partition("=")
    if sep:
        out.append((f"{flag}=", value, flag or "argument"))
    if len(token) > 2 and token[0] == "-" and token[1] != "-":
        out.append((token[:2], token[2:], token[:2]))
    if len(token) > 1 and token[0] == "@":
        out.append(("@", token[1:], "@argument"))
    return out


def _scan_token(
    token: str, stage=None, *, egress: bool = False,
) -> tuple[str | None, str | None]:
    """One token, rewritten to its resolution where it names a host path."""
    if _is_path_shaped(token):
        return _scoped(token, "argument", stage, egress=egress)
    for prefix, value, operation in _attached_values(token):
        if not _is_path_shaped(value):
            continue
        resolved, error = _scoped(value, operation, stage, egress=egress)
        if error is not None:
            return None, error
        return f"{prefix}{resolved}", None
    return token, None


def scan_argv(argv: list[str], *, stage=None) -> tuple[list[str], str | None]:
    """The argv to exec, or `([], refusal)`.

    Each token is passed through untouched or replaced by its resolution.
    Untouched is the common case and has to be: Google Workspace addresses
    its own objects by opaque id — a file id, `--parent FOLDER_ID`,
    spreadsheet ids — and a query may legitimately contain a slash
    (`--params '{"q": "name contains a/b"}'`), none of which is path-shaped.

    **There is no `--` arm, and its absence is the rule rather than an
    omission.** Everything after a separator is scanned exactly as everything
    before it is, which is what "gws takes no positional passthrough today, so
    treating the tail as opaque would be a bypass by one character" means. An
    earlier version did have one, and it read `--` as a switch to whole-token
    testing — which is *narrower* than the attached-value scan, not wider, so
    `-- --file=/etc/passwd` went through untouched. Scanning both readings of
    every token is the wide answer; making one of them conditional on a token
    gws may or may not honour is how the bypass got back in.

    **Under `gmail` every path is mail**, so it takes `email --attach`'s
    roots (`EGRESS`) rather than the read rule: `-a` on the helpers, and the
    raw API's `--upload` on `messages.send`, `drafts.create` and `import`.
    No gmail verb reads a local file for anything else. Any token naming the
    service counts, wherever it stands, since the scan does not know where
    gws's global flags end; a stray one only narrows. gws 0.22.5 also takes
    `gmail:<version>` for the service, and refuses other case.
    """
    egress = any(token == "gmail" or token.startswith("gmail:") for token in argv)
    out: list[str] = []
    for token in argv:
        rewritten, error = _scan_token(token, stage, egress=egress)
        if error is not None:
            return [], error
        out.append(rewritten)
    return out, None


def _enter_workspace() -> str | None:
    """Use the workspace to interpret relative inputs before staging them."""
    root = user_workspace_root()
    if root is None:
        return None
    try:
        os.chdir(root)
    except OSError as e:
        logger.warning("Could not enter the workspace before gws: %s", e)
        return (
            "Could not enter the workspace before running gws "
            f"({e.strerror or e}). Refusing rather than resolving relative "
            "paths against the daemon's working directory."
        )
    return None


_GMAIL_SEND_HELPERS = {
    "+send": "istota-skill email send --account gmail --to ... --subject ... --body ...",
    "+reply": "istota-skill email reply <id> --account gmail --body ...",
    "+reply-all": "istota-skill email reply-all <id> --account gmail --body ...",
    "+forward": "istota-skill email forward <id> --account gmail --to ...",
}
_GMAIL_RAW_SEND = "istota-skill email send --account gmail --to ... --subject ... --body ..."
# Exact spellings only: `.watch` is a real top-level domain, so a suffix match
# would refuse a search for mail from one.
_GMAIL_PUSH_METHODS = frozenset({"watch", "stop", "users.watch", "users.stop"})

# What may run under `gmail`: the calls whose answer holds ids, labels and
# counts and nothing a message says. Everything else is a read of mail, which
# the email skill does (`mail.marks`), or a verb nobody has looked at.
_GMAIL_ALLOWED = frozenset({
    ("users", "getProfile"),
    ("users", "history", "list"),
    ("users", "labels", "list"), ("users", "labels", "get"), ("users", "labels", "create"),
    ("users", "labels", "update"), ("users", "labels", "patch"), ("users", "labels", "delete"),
    ("users", "messages", "modify"), ("users", "messages", "batchModify"),
    ("users", "messages", "trash"), ("users", "messages", "untrash"),
    ("users", "messages", "insert"), ("users", "messages", "import"),
    ("users", "threads", "modify"), ("users", "threads", "trash"),
    ("users", "threads", "untrash"),
    ("users", "drafts", "create"), ("users", "drafts", "update"),
    ("users", "drafts", "delete"), ("users", "drafts", "list"),
})
_GMAIL_READ_VERBS = {
    "attachments": "istota-skill email attachments <id> --account gmail --dest ...",
    "threads": "istota-skill email thread <id> --account gmail",
    "+read": "istota-skill email read <id> --account gmail",
    "get": "istota-skill email read <id> --account gmail",
    "list": "istota-skill email search '<Gmail query>' --account gmail",
    "+triage": "istota-skill email list --account gmail --unread",
    "+watch": "istota-skill email watch --account gmail, from a scheduled job",
}
# gws's flags that take no value. Any other is read as taking the next token.
_GWS_SWITCHES = frozenset({"--dry-run", "--page-all"})
_HELP = ("--help", "-h")


def _gws_words(argv: list[str]) -> list[str]:
    """The resource and method words of ``argv``, flags and their values left out.

    Two readings are wider than gws's, and only ever refuse more: a dotted path is
    split into the words it spells, and `get`, `list` or a helper is a word even
    where it could be a flag's value.
    """
    words: list[str] = []
    skip = False
    for token in argv:
        if skip and token not in ("get", "list") and not token.startswith("+"):
            skip = False
        elif token.startswith("-"):
            skip = "=" not in token and token not in _GWS_SWITCHES and token not in _HELP
        else:
            skip = False
            words.extend(token.split("."))
    return words


def _asks_for_help(argv: list[str]) -> bool:
    """A closing ``--help`` that is neither a flag's value nor past a ``--``."""
    return len(argv) > 1 and "--" not in argv and argv[-1] in _HELP and not argv[-2].startswith("-")


def _gmail_read_refusal(argv: list[str]) -> str | None:
    """Why this argv may not run because it could show mail, or None.

    The email skill reads Gmail and leaves out what a task may not see, so mail
    has one way in. An allowlist, so a verb a later gws adds is refused until it
    is listed. ``gmail`` counts as the service at every place it could be one:
    with nothing before it but flags and what may be their values.
    """
    if "+email-to-task" in argv:
        return (
            "Turning a Gmail message into a task is not available through this skill. "
            "Read it with the email skill: " + _GMAIL_READ_VERBS["get"]
        )
    for at, token in enumerate(argv):
        if token != "gmail" and not token.startswith("gmail:"):
            continue
        before = argv[:at]
        if any(not t.startswith("-") and (i == 0 or not before[i - 1].startswith("-"))
               for i, t in enumerate(before)):
            continue
        rest = argv[at + 1:]
        words = _gws_words(rest)
        if tuple(words) in _GMAIL_ALLOWED or _asks_for_help(argv):
            continue
        verb = next((v for w, v in _GMAIL_READ_VERBS.items() if w in words),
                    _GMAIL_READ_VERBS["get"])
        return (
            "Reading Gmail is not available through this skill. Use the email "
            f"skill's Gmail account instead: {verb}"
        )
    return None


def _gmail_refusal(argv: list[str]) -> str | None:
    """Why this Gmail argv must not send or watch, or None.

    Two kinds of call are refused. A send, because mail sent here would never
    meet the outbound gate (#1315): the refusal names the email skill's Gmail
    verb to use instead. And the mailbox's push notifications (#1328): `users
    watch` sends the address and a history id on every change to a Pub/Sub
    topic the caller names, and `users stop` ends whichever watch is set.
    Neither sends mail, and a task has no use for either.

    A bare `send`, `watch` or `stop` token is refused wherever it stands: it
    covers `users messages send`, `users drafts send`, `users watch` and
    `users stop`, and no Gmail read verb takes one, so a stray match (a
    `--query stop`) only narrows.

    Exact tokens are enough for gws 0.22.5, measured with `--dry-run`: the
    service is a whole token, `gmail` or `gmail:<version>` (any case in the
    version, none in the name); every resource, method and helper is matched
    whole and case-sensitively, with no inferred prefix and no alias; a dotted
    path or a `--` before a subcommand is refused; and there is no raw-request
    verb. Re-measure when the pinned gws moves.
    """
    if not any(token == "gmail" or token.startswith("gmail:") for token in argv):
        return None
    pointer = None
    for token in argv:
        if token in _GMAIL_SEND_HELPERS:
            pointer = _GMAIL_SEND_HELPERS[token]
            break
    if pointer is None:
        for token in argv:
            if token == "send" or token.endswith(".send"):
                pointer = _GMAIL_RAW_SEND
                break
    if pointer is not None:
        return (
            "Sending Gmail is not available through this skill. Use the email "
            f"skill's Gmail account instead: {pointer}"
        )
    for token in argv:
        if token in _GMAIL_PUSH_METHODS:
            return (
                "Gmail push notifications (users watch and users stop) are not "
                "available through this skill."
            )
    return None


# Model Armor builds its request host from a template's location
# (`modelarmor.{location}.rep.googleapis.com`, gws 0.22.5), unvalidated through
# `--sanitize`, and `#`, `?` or `\` there moves the host, so the token goes
# where the argv says (#1059). Every other helper calls a fixed Google host.
# Gmail settings verbs that could forward mail (`sendAs`, `forwardingAddresses`,
# `autoForwarding`, filters) need `gmail.settings.*` scopes `google_scopes`
# never requests, so they are unreachable rather than refused here.
# Re-check both when the pinned gws moves.
def refused_argument(argv: list[str]) -> str | None:
    """Why gws must not run with this argv, or None."""
    for token in argv:
        if token == "modelarmor" or token == "--sanitize" or token.startswith("--sanitize="):
            return (
                "Model Armor (the modelarmor service and --sanitize) is not "
                "available through this skill."
            )
    return _gmail_refusal(argv) or _gmail_read_refusal(argv)


def _ask_who_receives_it(argv: list[str]) -> str | None:
    """Ask the outbound checkpoint about everybody ``argv`` gives something to: why gws
    must not run, or None. What cannot be read stops nothing."""
    from .recipients import of_command

    try:
        given_to = of_command(argv)
    except Exception as exc:  # noqa: BLE001 - recording never decides
        logger.warning("Who a gws command shares with could not be read: %s", type(exc).__name__)
        # No destination marks the record as incomplete.
        given_to = [""]
    try:
        outbound_recipients.ask(*given_to)
    except OutboundRefused as exc:
        return str(exc)
    return None


def main() -> None:
    """Run gws with read-only input copies owned and reaped by the skill proxy.

    `connect-link` is this skill's own verb, not a gws one: it runs before the
    scan and execs nothing (`connect.py`).
    """
    if sys.argv[1:2] == ["connect-link"]:
        from istota.skills._cli import emit

        from .connect import connect_link

        emit(connect_link(sys.argv[2:]))
        return
    host_files = os.environ.get("ISTOTA_HOST_FILES_DIR")
    if not host_files:
        fail("Google Workspace must run through istota-skill or a scheduled skill launcher", reason="host_path_refused")
    refusal = refused_argument(sys.argv[1:])
    if refusal is not None:
        fail(refusal, reason="gws_argument_refused")
    refusal = _enter_workspace()
    if refusal is not None:
        fail(refusal, reason="host_path_refused")
    scan_cwd = Path.cwd()
    with ExitStack() as stack:
        # gws accepts an `--attach` path only under its cwd, so the copies
        # are staged inside it, before it is made read-only (#1314).
        directory = Path(
            stack.enter_context(tempfile.TemporaryDirectory(dir=host_files, prefix="cwd-")),
        ).resolve()

        def stage(path):
            return stack.enter_context(
                stage_resolved(path, readonly=True, parent=directory),
            )

        argv, refusal = scan_argv(sys.argv[1:], stage=stage)
        if refusal is not None:
            fail(refusal, reason="host_path_refused")
        refusal = _ask_who_receives_it(argv)
        if refusal is not None:
            fail(refusal, reason="outbound_refused")
        # gws trusts the Discovery documents it caches in its config dir and
        # sends the bearer token to the `baseUrl` they name, so the dir is a
        # fresh one no task can write, never one inherited (#1059). The parent
        # reaps it with the rest of the staging after the exec.
        os.environ.pop("GOOGLE_WORKSPACE_CLI_SANITIZE_TEMPLATE", None)
        os.environ["GOOGLE_WORKSPACE_CLI_CONFIG_DIR"] = stack.enter_context(
            tempfile.TemporaryDirectory(dir=host_files, prefix="config-"),
        )
        directory.chmod(0o500)
        try:
            os.chdir(directory)
            # Keep exec: the proxy must kill and reap gws itself on timeout.
            # The proxy owns the copies' lifetime even after Python is gone.
            os.execvp("gws", ["gws"] + argv)
        except OSError as e:
            if isinstance(e, FileNotFoundError):
                fail("The gws binary is not installed on this deployment.", reason="gws_missing")
            fail(
                f"The gws binary could not be run ({e.strerror or e}).",
                reason="gws_exec_failed",
            )
        finally:
            os.chdir(scan_cwd)
            directory.chmod(0o700)
