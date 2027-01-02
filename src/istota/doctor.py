"""Runtime self-check: every environmental fact istota depends on, named once.

A whole class of istota bug is invisible to the test suite by construction. The
suite asserts against Python objects on a developer's macOS host; production is
a built image, a rendered ``config.toml``, a ``PATH`` and a bubblewrap
namespace. The forge-CLI failures (ISSUE-263 and its neighbours) were all the
same shape — a disagreement between what the code assumed about its runtime and
what the runtime was — and none of them was a Python defect.

This module writes those assumptions down. Each check answers one question
about the host, returns a :class:`CheckResult`, and never raises. It runs at
daemon start-up, on a scheduler interval, from ``istota doctor``, from the admin
dashboard and from the ``self-check`` heartbeat. It is also the
oracle the image and smoke test tiers reuse instead of hand-writing assertions
that drift from the code.

The heartbeat is recent. ``heartbeat._check_self`` and the old ``!check``
command (removed in ISSUE-698, in favour of ``istota doctor``) each carried a
near-verbatim copy of the other — the same five probes in the same order, about
180 duplicated lines — and both had drifted from this registry and from each
other. ``tests/test_doctor.py::test_no_hand_rolled_health_probe``
is what stops them growing back.

Two constraints shape the design and are easy to violate by accident:

**No check on the config-load path may spawn a process.** ``_validate_forge_clis``
is called unconditionally from ``load_config``, and ``load_config`` runs in the
daemon, the web app, the webhook receiver, every CLI invocation, and every
host-side skill CLI the skill proxy spawns *per call*. ``probe=False`` is what
keeps a free ``os.path.exists`` from becoming five ``--version`` spawns.

**A check can only be an oracle for a test if the test names the environment
that makes it run.** The ``developer.*`` checks ``SKIP`` when no Git account is
connected — correct for an operator, and fatal for a test, because a suite
asserting "no FAIL" is green on exactly the broken image. Callers asserting over
doctor must assert the checks they care about did not ``SKIP``.

Plain functions over plain data: no classes beyond the frozen result record, and
no decorator-driven registration — a decorator makes the set of checks depend on
what happened to be imported.
"""

from __future__ import annotations

import base64
import binascii
import errno
import importlib.util
import ipaddress
import json
import logging
import math
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Collection, Iterable
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from istota.lib.url_redact import REDACTED as _REDACTED
from istota.lib.url_redact import redact_userinfo as _redact_userinfo

from istota.lib import du
from istota.lib import mountinfo
from istota.lib import sqlite_util
from istota.lib.workspace_marker import (
    FSTYPE_ENV, MARKER_NAME, RCLONE_FSTYPE, expected_fstype, marker_present,
    marker_required, undeclared_mount,
)
from istota.sandbox import cgroup as task_cgroup
from istota.sandbox.forge_cli import FORGE_GITEA, FORGES
from istota.sandbox.user_scope import is_within, paths_overlap

if TYPE_CHECKING:  # pragma: no cover - typing only; a runtime import is a cycle
    import sqlite3

    from .config import Config
    from istota.credentials.forge_accounts import Survey
    from istota.sandbox.developer_scope import Owner
    from istota.usage.subscription import UsageSnapshot, UsageWindow

logger = logging.getLogger(__name__)

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"

# What a check is a property *of*. An image-scoped check can be answered by a
# bare `docker run` with no volumes; a deployment-scoped one needs a real
# install (a mount, a database, a network). The image test tier asserts only
# over the former — without the split it would fail on a perfectly good image
# (no /mnt/shared, no DB), and the tempting repair is to soften the runtime
# check, which weakens the product to make a test green.
IMAGE, DEPLOYMENT = "image", "deployment"

# How long a probed subprocess gets. Doctor runs on the start-up path and from
# an HTTP handler; an unbounded wait on a wedged binary is an outage.
PROBE_TIMEOUT = 10

# The deep sandbox probe spawns bubblewrap around a shell. Bounded separately
# and more generously, and a timeout is reported as FAIL rather than hanging.
DEEP_TIMEOUT = 30

# How long the live model probe gets. The same 30s both hand-rolled health
# probes used, kept as its own name rather than borrowing DEEP_TIMEOUT, which
# is the deep phase's budget: sharing the constant would couple two unrelated
# waits.
MODEL_PROBE_TIMEOUT = 30

# Below this length a configured "credential" is a placeholder or a mode string,
# not something worth scanning rendered output for.
_MIN_SECRET_LEN = 8



@dataclass(frozen=True)
class CheckResult:
    """One answer about the host.

    ``name`` is a stable dotted id and the only thing machine consumers key on.
    ``detail`` is one line saying what was *observed* — never what was expected,
    and never a credential. ``remedy`` says what to do about it and is required
    for every ``WARN`` and ``FAIL``; a finding an operator cannot act on is a
    log line, not a check.

    ``code`` tells apart the findings of one check for a caller that acts on
    them, where ``detail`` is only for reading. Empty for most checks.
    """

    name: str
    status: str
    detail: str
    remedy: str = ""
    scope: str = DEPLOYMENT
    code: str = ""


# A check takes the loaded config and whether it may spawn anything, and
# returns one result or several.
Check = Callable[["Config", bool], "CheckResult | list[CheckResult]"]


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------


def _run(
    argv: list[str], *, timeout: int = PROBE_TIMEOUT, env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess | None:
    """Run `argv`, returning None on anything that stops it producing output.

    Every caller is a check, and a check that let an OSError out would take the
    daemon's start-up path with it. ``env`` replaces the environment whole;
    ``None`` inherits this process's.
    """
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, check=False, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _executable(path: str | Path) -> bool:
    p = Path(path)
    return p.is_file() and os.access(p, os.X_OK)


def _binary_status(path: str, *, probe: bool) -> tuple[str, str]:
    """``(status, detail)`` for "is this binary usable", honouring `probe`.

    Under ``probe=False`` the answer comes from the filesystem alone and says
    so, because an operator reading the result otherwise cannot tell whether
    anything was actually executed.
    """
    p = Path(path)
    if not p.exists():
        return FAIL, f"{path} does not exist"
    if not _executable(p):
        return FAIL, f"{path} is present but not executable"
    if not probe:
        return OK, f"{path} exists and is executable (not executed: probe disabled)"
    result = _run([str(p), "--version"])
    if result is None:
        return FAIL, f"{path} could not be executed"
    if result.returncode != 0:
        return FAIL, f"{path} exited {result.returncode} on --version"
    # `tea` colours its version with no terminal there.
    banner = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout or result.stderr or "").strip().splitlines()
    return OK, f"{path}: {banner[0] if banner else 'ran, no version output'}"


def _dev_gate(config: "Config") -> tuple[object | None, str]:
    """The developer skill's gating, lifted verbatim from ``_validate_forge_clis``.

    Returns ``(developer_config, "")`` when the checks should run, or
    ``(None, reason)`` when they must ``SKIP``. Without this a tokenless
    developer-skill deployment goes from silent today to alerting after this
    lands, and the boot alert makes that loud.
    """
    dev = getattr(config, "developer", None)
    if dev is None or not dev.enabled:
        return None, "developer skill is disabled"
    if not dev.repos_dir:
        return None, "developer skill has no repos_dir configured"
    return dev, ""


def _looks_like_a_user_id(value: str) -> bool:
    """A GitLab username is never all ASCII digits, so this can only be an id.

    ``str.isdigit`` is Unicode-wide — Arabic-Indic digits and a superscript two
    both answer True — and none of those is a user id either, so an ASCII test
    keeps the WARN's wording ("which is a user id") true of what it matched.
    """
    return value.isascii() and value.isdigit()


def _forge_token_gate(config: "Config", only: str = "") -> str:
    """"" when some task has a forge token or is about to, else the reason to SKIP.

    That is a user's connected Git account, or a ``[developer]`` token that was
    not copied to the users yet. The second also keeps the ``image`` checks
    answerable in a container with no database. With ``only``, a connected
    account for that one forge.

    Runs inside every ``load_config``: it counts rows and opens none.
    """
    import sqlite3

    from istota.credentials import forge_accounts

    reason = f"no {forge_accounts.LABELS[only]} account is connected" if only else "no Git account is connected"
    try:
        if Path(config.db_path).is_file():
            conn = sqlite_util.connect_read_only(config.db_path)
            try:
                conn.row_factory = sqlite3.Row
                if only:
                    return "" if forge_accounts.count_accounts(conn, [only]) else reason
                waiting = not all(forge_accounts.operator_tokens(conn, config).values())
                return "" if waiting or forge_accounts.count_accounts(conn) else reason
            finally:
                conn.close()
    except Exception as exc:  # noqa: BLE001 - `runtime.framework_db` says what is wrong
        reason = f"the connected Git accounts could not be read ({type(exc).__name__})"
    if only:
        return reason
    return "" if forge_accounts.operator_tokens(None, config) else reason


def _bwrap_usable() -> bool:
    """Whether bubblewrap can actually create a namespace here.

    Delegates to the executor's own cached probe so doctor and the sandbox agree
    on one answer. Imported lazily: `executor` pulls in most of the package.
    """
    try:
        from .executor import _bwrap_available

        return _bwrap_available()
    except Exception:  # pragma: no cover - defensive; never fail a check
        return False


# ---------------------------------------------------------------------------
# runtime.*
# ---------------------------------------------------------------------------


def check_platform(config: "Config", probe: bool) -> CheckResult:
    """OS and architecture, reported always.

    Everything istota knows about its own runtime has historically been asserted
    on darwin — the one platform that cannot run the sandbox. Saying so out loud
    is the cheapest check here and the one that explains the others.
    """
    system, machine = platform.system(), platform.machine()
    detail = f"{system} {machine}"
    if system == "Linux":
        return CheckResult("runtime.platform", OK, detail, scope=IMAGE)
    if getattr(config.security, "sandbox_enabled", False):
        return CheckResult(
            "runtime.platform",
            FAIL,
            f"{detail}; bubblewrap sandboxing is enabled but only runs on Linux",
            remedy=(
                "Run on Linux, or set [security] sandbox_enabled = false to "
                "accept an unsandboxed deployment."
            ),
            scope=IMAGE,
        )
    return CheckResult(
        "runtime.platform",
        WARN,
        f"{detail}; not a supported deployment platform",
        remedy="Linux + bubblewrap is the only supported deployment shape.",
        scope=IMAGE,
    )


def check_bwrap(config: "Config", probe: bool) -> CheckResult:
    """``bwrap`` is installed and runnable. The sandbox is the per-user boundary."""
    if not getattr(config.security, "sandbox_enabled", False):
        return CheckResult(
            "runtime.bwrap", SKIP, "sandbox is disabled ([security] sandbox_enabled)", scope=IMAGE
        )
    path = shutil.which("bwrap")
    if path is None:
        return CheckResult(
            "runtime.bwrap",
            FAIL,
            "bwrap is not on PATH",
            remedy="Install bubblewrap (apt-get install bubblewrap).",
            scope=IMAGE,
        )
    status, detail = _binary_status(path, probe=probe)
    return CheckResult(
        "runtime.bwrap",
        status,
        detail,
        remedy="" if status == OK else "Install a working bubblewrap; the sandbox needs it.",
        scope=IMAGE,
    )


def check_linked_resource_binds(config: "Config", probe: bool) -> CheckResult:
    """This bwrap can bind from a descriptor, the only way a linked folder is bound.

    Without ``--ro-bind-fd`` every task runs with no linked folders (ISSUE-881),
    and the only other sign is an ERROR line per task. It runs ``bwrap --help``,
    so it skips under ``probe=False``.
    """
    name = "security.linked_resource_binds"
    if not probe:
        return CheckResult(name, SKIP, "not probed")
    from . import executor

    if not executor.effective_sandboxing(config):
        return CheckResult(name, SKIP, "no sandbox here, so nothing is bound")
    if executor._bwrap_fd_bind_binary() is None:
        return CheckResult(
            name, WARN,
            "this bwrap has no --ro-bind-fd, so tasks run without linked folders",
            remedy="Install the bubblewrap Debian 13 ships.",
        )
    return CheckResult(name, OK, "bwrap binds linked folders from a descriptor")


def check_pdf_tools(config: "Config", probe: bool) -> CheckResult:
    """``pdftotext`` and ``pdftoppm`` (poppler-utils) for the health module.

    Health's PDF uploads read text with ``pdftotext`` and rasterise scanned
    lab reports with ``pdftoppm``. Without them every PDF drops to vision-mode
    extraction, which still works but is slower and costs a model read per
    upload, and nothing on the upload route says why (#696: the image shipped
    without poppler-utils). A ``WARN`` rather than a ``FAIL`` for that reason.
    Presence only, so it spawns nothing under either ``probe``.
    """
    name = "runtime.pdf_tools"
    missing = [b for b in ("pdftotext", "pdftoppm") if shutil.which(b) is None]
    if missing:
        return CheckResult(
            name,
            WARN,
            f"not on PATH: {', '.join(missing)}; health PDF uploads fall back to "
            "vision-mode extraction",
            remedy="Install poppler-utils.",
            scope=IMAGE,
        )
    return CheckResult(name, OK, "pdftotext and pdftoppm are on PATH", scope=IMAGE)


def check_memory_vector_search(config: "Config", probe: bool) -> CheckResult:
    """Whether memory search has its vector half, or runs BM25 only (ISSUE-1096).

    sqlite-vec 0.1.6's arm64 wheel shipped a 32-bit library, so every arm64
    image fell back to BM25 with one DEBUG line. Asks the loader search itself
    uses. Loads a library in-process and spawns nothing, so `probe` changes
    nothing. A failed load is a WARN, like `runtime.pdf_tools`: search still
    answers, only worse. An install without the memory-search extra is a SKIP.
    """
    name = "memory.vector_search"
    if not config.memory_search.enabled:
        return CheckResult(name, SKIP, "memory search is disabled ([memory_search] enabled)", scope=IMAGE)
    from .memory import search as memory_search

    state, detail = memory_search.vector_search_status()
    if state == "loaded":
        return CheckResult(
            name, OK, f"sqlite-vec {detail} loads; memory search is BM25 plus vector", scope=IMAGE,
        )
    if state in ("not_installed", "no_embeddings"):
        return CheckResult(
            name, SKIP,
            f"{detail} (the memory-search extra), so memory search is BM25 only",
            scope=IMAGE,
        )
    return CheckResult(
        name, WARN,
        f"sqlite-vec is installed and does not load, so memory search is BM25 only: {detail}",
        remedy=(
            "Update istota (`istota-stack update` on the stack): releases from this fix pin a "
            "sqlite-vec whose arm64 build loads. Elsewhere, install a sqlite-vec build for this "
            "platform, with a Python whose sqlite3 can load extensions."
        ),
        scope=IMAGE,
    )


def check_speech_model(config: "Config", probe: bool) -> CheckResult:
    """Which speech model is configured, and whether it can transcribe here (#1511).

    There is no second model behind it, so while it is missing or does not fit,
    voice messages reach the bot without a transcript. Looks at files and sizes,
    makes no request and loads no engine, so `probe` changes nothing.
    """
    from .lib import local_models
    from .skills.whisper import models as speech

    name = "runtime.speech_model"
    if (problem := config.transcription.problem()) is not None:
        return CheckResult(
            name, FAIL, f"{problem}. No recording is transcribed",
            remedy="Correct [transcription] model in config.toml and restart Istota.", scope=DEPLOYMENT,
        )
    if (reason := speech.why_not_wanted(config)) is not None:
        return CheckResult(name, SKIP, f"speech transcription is off: {reason}", scope=DEPLOYMENT)
    configured = config.transcription.model
    fetch = (
        "Istota downloads it in the background after it starts, and logs why when it cannot. "
        "To do it now, run `istota local-models download {}` on the server."
    )
    try:
        model = speech.configured_model(configured)
        downloaded = local_models.local_copy(model) is not None
        detector = speech.detector_weights() is not None
    except speech.ModelUnavailable:
        model, downloaded, detector = None, False, False
    except OSError as e:
        return CheckResult(
            name, WARN, f"the model files cannot be read ({type(e).__name__})",
            remedy="Check the Hugging Face cache directory of the user Istota runs as.", scope=DEPLOYMENT,
        )
    if model is None or not downloaded:
        return CheckResult(
            name, WARN, f"{configured} is configured and not downloaded, so no recording is transcribed",
            remedy=fetch.format(configured), scope=DEPLOYMENT,
        )
    total = speech.get_total_memory_gb()
    if model.memory_gb > total:
        return CheckResult(
            name, WARN,
            f"{configured} needs {model.memory_gb:g} GB of memory and this machine has {total:.1f} GB, "
            "so no recording is transcribed",
            remedy=f"Set a smaller model in [transcription] model, such as {local_models.COHERE_NANO.name}.",
            scope=DEPLOYMENT,
        )
    if not detector:
        return CheckResult(
            name, WARN,
            f"{configured} is downloaded and {local_models.LANGUAGE_DETECTOR.name} is not, so speech in a "
            "language the model does not know comes back as wrong text",
            remedy=fetch.format(local_models.LANGUAGE_DETECTOR.name), scope=DEPLOYMENT,
        )
    return CheckResult(
        name, OK, f"{configured} is downloaded, and needs {model.memory_gb:g} GB of memory while it runs",
        scope=DEPLOYMENT,
    )


def _reachable_kinds(config: "Config") -> frozenset[str]:
    """The brain kinds a task on this deployment could run under.

    Imported per call rather than at module scope: ``istota.brain`` pulls in
    every brain implementation, and this module is reached from the config-load
    path, where three checks run inside every ``load_config``.
    """
    from .brain import reachable_brain_kinds

    return reachable_brain_kinds(getattr(config, "brain", None))


#: The kinds that exec the ``claude`` CLI, so a deployment reaching either of
#: them needs the binary. Restated here rather than asked of a brain instance,
#: which would mean constructing one to answer a question about a name.
#:
#: **Not imported from ``brain``, and the members are not the point.** Four
#: other constants in the tree hold the same set — ``brain._fallback``'s
#: ``SUBSCRIPTION_BRAIN_KINDS``, ``config._ANTHROPIC_BRAIN_KINDS`` and two
#: inline tuples in ``executor`` — and between them they answer three
#: *different* questions: which quota a usage limit belongs to, which kinds the
#: Anthropic-only advisor tool can reach, and which deliver image pixels through
#: the CLI's own ``Read`` (both ``executor`` tuples ask that last one). They
#: agree today by coincidence, and collapsing them would make one of those questions answer for the others the
#: next time a kind moves. Importing would also cost the config-load path: this
#: module is reached from ``load_config`` and ``istota.brain`` pulls in every
#: brain implementation, which is why ``_reachable_kinds`` imports lazily.
_CLI_BRAIN_KINDS = frozenset({"claude_code"})


def check_model_cli(config: "Config", probe: bool) -> CheckResult:
    """The ``claude`` CLI the subprocess brains exec.

    Resolved from the daemon's PATH, matching ``ClaudeCodeBrain``'s own spawn
    (``["claude", "-p", ...]``) — a check against a path the brain does not use
    would be asserting about the wrong thing.

    Asks the *reachable* set rather than ``brain.kind``, so a deployment whose
    base kind is ``native`` but which routes a source type to the CLI, falls
    back to it, or lets a room pin it is still told when the binary is missing.
    Before that it SKIPped, and the operator found out from a failed task.
    """
    reachable = _reachable_kinds(config)
    kinds = sorted(reachable & _CLI_BRAIN_KINDS)
    if not kinds:
        return CheckResult(
            "runtime.model_cli",
            SKIP,
            "no reachable brain kind execs the `claude` CLI "
            f"(reachable: {', '.join(sorted(reachable)) or 'none'})",
            scope=IMAGE,
        )
    reached = ", ".join(kinds)
    path = shutil.which("claude")
    # Set by the image build: whether Claude Code was installed, and at which
    # pinned version (CLAUDE_CODE_VERSION in host.env, through istota-stack).
    built_without = os.environ.get("ISTOTA_CLAUDE_CODE_INSTALLED") == "0"
    pin = os.environ.get("ISTOTA_CLAUDE_CODE_VERSION", "").strip()
    if path is None:
        return CheckResult(
            "runtime.model_cli",
            FAIL,
            f"{reached} is reachable on this deployment but there is no `claude` on PATH"
            + (" (this image was built without Claude Code)" if built_without else ""),
            remedy=(
                "Rebuild the images: `istota-stack update <current tag>` builds with "
                "Claude Code when config.toml names a brain that runs it."
                if built_without
                else "Install the Claude Code CLI, or stop routing tasks to it."
            ),
            scope=IMAGE,
        )
    status, detail = _binary_status(path, probe=probe)
    if status == OK and probe and pin and pin not in detail:
        return CheckResult(
            "runtime.model_cli",
            WARN,
            f"{detail}, but the image pins Claude Code {pin}",
            remedy=(
                "Something updated the CLI in place; the autoupdater is off in the "
                "image. Rebuild with `istota-stack update <current tag>`."
            ),
            scope=IMAGE,
        )
    return CheckResult(
        "runtime.model_cli",
        status,
        detail,
        remedy="" if status == OK else "Reinstall the Claude Code CLI.",
        scope=IMAGE,
    )


def check_gitleaks(config: "Config", probe: bool) -> CheckResult:
    """``gitleaks`` with the ``git`` subcommand, wherever developer tasks commit.

    `.githooks/pre-commit` refuses every unattended commit when gitleaks is
    missing or predates 8.19, so a deployment without it has a developer skill
    that clones, edits and then cannot commit (#695: the image shipped without
    it and nothing said so). Under ``probe`` this asks the binary the hook's own
    question, ``gitleaks git --help``, so the two cannot disagree.
    """
    name = "runtime.gitleaks"
    dev, reason = _dev_gate(config)
    if dev is None:
        return CheckResult(name, SKIP, reason, scope=IMAGE)
    remedy = (
        "Install gitleaks >= 8.19 from the upstream release (the image pins it); "
        "the pre-commit hook refuses every unattended commit without it."
    )
    path = shutil.which("gitleaks")
    if path is None:
        return CheckResult(
            name, FAIL, "no `gitleaks` on PATH", remedy=remedy, scope=IMAGE
        )
    if not probe:
        return CheckResult(
            name, OK, f"{path} is on PATH (not executed: probe disabled)", scope=IMAGE
        )
    result = _run([path, "git", "--help"])
    if result is None or result.returncode != 0:
        return CheckResult(
            name,
            FAIL,
            f"{path} has no working `git` subcommand, so it is missing or older than 8.19",
            remedy=remedy,
            scope=IMAGE,
        )
    return CheckResult(name, OK, f"{path} has the `git` subcommand", scope=IMAGE)


def check_gws(config: "Config", probe: bool) -> CheckResult:
    """``gws``, the binary the google_workspace skill execs, when it is enabled."""
    name = "runtime.gws"
    gw = getattr(config, "google_workspace", None)
    if gw is None or not gw.enabled:
        return CheckResult(name, SKIP, "google_workspace is disabled", scope=IMAGE)
    path = shutil.which("gws")
    if path is None:
        return CheckResult(
            name,
            FAIL,
            "google_workspace is enabled but there is no `gws` on PATH",
            remedy="Install the pinned gws release, or disable [google_workspace].",
            scope=IMAGE,
        )
    status, detail = _binary_status(path, probe=probe)
    return CheckResult(
        name,
        status,
        detail,
        remedy="" if status == OK else "Install a working gws release.",
        scope=IMAGE,
    )


def _native_key_holders(config: "Config", provider_id: str) -> int:
    """How many configured users have their own key for ``provider_id``
    (a ``provider_keys``/``<provider_id>`` secret).

    **Its own read-only query rather than ``secrets_store.secret_exists``**:
    that helper opens the database read-write *and commits*, and against a
    missing file it creates a zero-byte database that later reads as corruption
    rather than as absence. So this goes through
    :func:`~istota.lib.sqlite_util.connect_read_only` like every other
    database-touching check here, which refuses the write and refuses to create.

    **What that helper does not buy is sidecar avoidance, which is the reverse
    of what this docstring used to claim** (ISSUE-458). A read-write open is the
    one that *removes* the ``-wal`` / ``-shm`` pair on last close; a ``mode=ro``
    open creates them and leaves them, owned by whoever ran the diagnostic — and
    a pair the daemon cannot write locks it out of its own database. That is why
    ``connect_read_only`` opens ``mode=rw`` and withholds the write with
    ``PRAGMA query_only``; its docstring carries the measurements.

    Presence, never the value: no decryption, so no provider credential enters
    this process and no ``last_accessed_at`` is bumped. Gated on the store's key
    being available, since without it no stored row can be read and counting one
    would report a credential the daemon cannot use. A row stored under a
    *rotated* key still reads as present — the one false OK left, and narrower
    than decrypting here would be worth.

    One query, and the user scoping is applied in Python rather than as an
    ``IN`` clause: the parameter count would then be the deployment's user
    count, which has a SQLite limit behind it, while the rows this selects are
    bounded by however many native keys exist. Scoped at all because a row left
    behind by a removed user would otherwise report a credential no current user
    has.

    Never raises — a missing database or an unreadable table is nought holders,
    which is the direction that reports a problem rather than hiding one.
    """
    conn = None
    try:
        from istota.credentials import store as secrets_store

        if not secrets_store.secret_key_available():
            return 0
        users = {str(u) for u in (getattr(config, "users", None) or {})}
        if not users:
            return 0
        db_path = Path(getattr(config, "db_path", "") or "")
        if not db_path.name or not db_path.exists():
            return 0
        conn = sqlite_util.connect_read_only(db_path)
        rows = conn.execute(
            "SELECT DISTINCT user_id FROM secrets WHERE service = ? AND key = ?",
            ("provider_keys", provider_id),
        ).fetchall()
        return len({str(row[0]) for row in rows} & users)
    except Exception:  # noqa: BLE001 — a check reports, it does not propagate
        logger.debug("native key secret lookup failed", exc_info=True)
        return 0
    finally:
        if conn is not None:
            conn.close()


#: Host spellings that mean "an endpoint on this machine or this network", where
#: a native provider commonly takes no API key at all. Lexical only: a check on
#: the config-load-adjacent path must not resolve a name, so a DNS-backed
#: private host is not recognised and takes the FAIL below.
_LOCAL_NATIVE_HOSTS = frozenset({"localhost", "host.docker.internal"})
_LOCAL_NATIVE_SUFFIXES = (".local", ".internal", ".lan", ".localhost")


def _native_endpoint_is_local(base_url: object) -> bool:
    """Whether ``base_url`` names an endpoint that plausibly needs no key.

    A single-label host counts, since a bare name is not a public provider —
    the cost of being wrong is a WARN where a FAIL was wanted, and the remedy
    is printed either way.
    """
    try:
        host = (urlsplit(str(base_url or "")).hostname or "").strip().lower()
    except Exception:  # noqa: BLE001 — a malformed URL is not a local endpoint
        return False
    if not host:
        return False
    if host in _LOCAL_NATIVE_HOSTS or host.endswith(_LOCAL_NATIVE_SUFFIXES):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "." not in host
    return address.is_loopback or address.is_private or address.is_link_local


def _legacy_native_sources(config: "Config") -> list:
    """The `config.LEGACY_PROVIDER_SOURCES` rows this install still uses.

    Read from the config file as a document plus this process's environment,
    since the loaded `Config` has already folded them into a provider.
    """
    from istota.config import legacy_provider_sources_in_use

    document: dict = {}
    path = getattr(config, "config_path", None)
    if path:
        try:
            import tomli

            document = tomli.loads(Path(path).read_text())
        except Exception:  # noqa: BLE001 - an unreadable file names no legacy source
            document = {}
    try:
        # The CLI's legacy key is `models.cli_auth`'s to report, not native's.
        return [row for row in legacy_provider_sources_in_use(document, os.environ) if not row.provider]
    except Exception:  # noqa: BLE001
        return []


#: Variables the CLI would read if they reached it, none of which any CLI env
#: carries from the daemon's environment now: set, they are ignored.
_IGNORED_CLI_VARIABLES = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")

#: How long an API-key source seen under "subscription" keeps the check red.
_API_KEY_SOURCE_WINDOW = timedelta(hours=24)


def check_cli_auth(config: "Config", probe: bool) -> CheckResult:
    """How the `claude` CLI authenticates (`[brain.claude_code] auth`).

    OK names the mode and whether it was written or derived from the
    environment, with the setting to write for a derived one. FAIL when a CLI
    brain is reachable with no credential at all, when
    `~/.claude/.credentials.json` exists under "api_key" (a token beside an API
    key), and when the API-key-source backstop recorded the CLI billing an API
    key under "subscription". WARN while the legacy `ANTHROPIC_API_KEY` is what
    supplies the key, naming the file to move it to. Names only, never a
    value; reads the environment, one file's existence and one `shared_kv` row.
    """
    from .llm.providers import (
        LEGACY_CLI_API_KEY,
        OAUTH_TOKEN_VARIABLE,
        anthropic_spec,
        cli_unconfigured_reason,
        process_cli_auth,
    )
    from .sandbox.claude_runtime_env import credentials_file_path

    name = "models.cli_auth"
    reachable = _reachable_kinds(config)
    if not reachable & _CLI_BRAIN_KINDS:
        return CheckResult(
            name, SKIP,
            f"no task on this deployment runs the claude CLI (reachable: {', '.join(sorted(reachable)) or 'none'})",
        )
    mode = process_cli_auth(config)
    written = getattr(config.brain.claude_code, "auth", "") in ("subscription", "api_key")
    notes: list[str] = []
    for variable in _IGNORED_CLI_VARIABLES:
        if os.environ.get(variable):
            notes.append(f"{variable} is set and ignored by the CLI")
    if mode != "api_key" and os.environ.get(LEGACY_CLI_API_KEY):
        notes.append(f"{LEGACY_CLI_API_KEY} is set and ignored by the CLI")
    note = f"; {'; '.join(notes)}" if notes else ""

    reason = cli_unconfigured_reason(config, mode)
    if reason is not None:
        return CheckResult(
            name, FAIL, f"the claude CLI cannot run: {reason}{note}",
            remedy=(
                'Set [brain.claude_code] auth = "subscription" with the token in the '
                'claude_code_oauth_token secret file, or "api_key" with the key in '
                "istota_provider_anthropic_api_key."
            ),
        )
    stale = credentials_file_path()
    if mode == "api_key" and (stale.exists() or stale.is_symlink()):
        return CheckResult(
            name, FAIL,
            f'{stale} exists under [brain.claude_code] auth = "api_key"; a subscription '
            f"token sits beside the API key{note}",
            remedy="Remove it: `istota cli-auth sync-credentials-file`, or restart the daemon.",
        )
    seen = _api_key_source_seen(config)
    if mode == "subscription" and seen is not None:
        return CheckResult(
            name, FAIL,
            f'the claude CLI reported an API key as its credential at {seen} under '
            f'[brain.claude_code] auth = "subscription", so some path put an API key in '
            f"front of it and the plan is not what is billed{note}",
            remedy=(
                "Find what sets ANTHROPIC_API_KEY or an apiKeyHelper for the CLI "
                "(a settings.json, the environment of an older release) and remove it."
            ),
        )
    if mode == "api_key" and not written and os.environ.get(LEGACY_CLI_API_KEY):
        spec = anthropic_spec(config)
        from_legacy = spec is not None and not os.environ.get("ISTOTA_PROVIDER_ANTHROPIC_API_KEY")
        if from_legacy:
            return CheckResult(
                name, WARN,
                f"{LEGACY_CLI_API_KEY} is read for one release as the anthropic provider's "
                "key and makes the CLI mode api_key; move it to the "
                "istota_provider_anthropic_api_key secret file and write "
                f'[brain.claude_code] auth = "api_key"{note}',
                remedy=(
                    "Put the key in istota_provider_anthropic_api_key (or "
                    'ISTOTA_PROVIDER_ANTHROPIC_API_KEY), set [brain.claude_code] auth = "api_key", '
                    "and empty the anthropic_api_key file."
                ),
            )
    if written:
        source = "written in [brain.claude_code] auth"
    elif mode == "subscription":
        source = (
            f"derived from {OAUTH_TOKEN_VARIABLE} in the environment; write "
            '[brain.claude_code] auth = "subscription" to fix it'
        )
    else:
        source = 'derived from the environment; write [brain.claude_code] auth = "api_key" to fix it'
    if mode == "api_key":
        spec = anthropic_spec(config)
        if spec is not None and not spec.inference_key:
            return CheckResult(
                name, WARN,
                f'auth = "api_key" ({source}) and the anthropic provider has no key, so '
                f"only a user's own key authenticates the CLI{note}",
                remedy="Put the key in the istota_provider_anthropic_api_key secret file.",
            )
    return CheckResult(name, OK, f"auth = {mode!r}, {source}{note}")


def _api_key_source_seen(config: "Config") -> str | None:
    """When the backstop last recorded an API-key source, if inside the window."""
    from .executor import API_KEY_SOURCE_KV_KEY, CLI_AUTH_KV_NAMESPACE

    try:
        import sqlite3

        from .lib.sqlite_util import connect_read_only

        path = getattr(config, "db_path", None)
        if not path or not Path(path).is_file():
            return None
        conn = connect_read_only(path)
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT updated_at FROM shared_kv WHERE namespace = ? AND key = ?",
                (CLI_AUTH_KV_NAMESPACE, API_KEY_SOURCE_KV_KEY),
            ).fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - a check never raises
        return None
    if row is None:
        return None
    try:
        seen = datetime.fromisoformat(str(row["updated_at"]).replace(" ", "T")).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    if datetime.now(timezone.utc) - seen > _API_KEY_SOURCE_WINDOW:
        return None
    return seen.strftime("%Y-%m-%d %H:%M UTC")


#: The families the default tiers name; each must have a current model.
_REQUIRED_FAMILIES = ("opus", "sonnet", "haiku")
#: `[brain.native]` catalogue keys renamed onto the provider and `[models]`.
_RENAMED_CATALOGUE_KEYS = {
    "model_catalog_fetch": "[providers.<id>] discover",
    "model_catalog_cache_ttl_hours": "[providers.<id>] discover_ttl_hours",
    "model_overrides": '[models.overrides."<provider>/<id>"]',
}
_UPDATE_SCRIPT = "scripts/update-anthropic-catalog.py"
_DISCOVERY_REMEDY = (
    "Check the daemon reaches the provider's /models (Anthropic's list bypasses any "
    "HTTPS_PROXY) and its key; the model-catalogue gate retries every 15 minutes."
)


def _config_document(config: "Config") -> dict:
    """The config file as a TOML document, or `{}` when there is none to read."""
    path = getattr(config, "config_path", None)
    if not path:
        return {}
    try:
        import tomli

        document = tomli.loads(Path(path).read_text())
    except Exception:  # noqa: BLE001 - an unreadable file says nothing here
        return {}
    return document if isinstance(document, dict) else {}


def _refused_provider_tables(config: "Config", document: dict) -> list[str]:
    """`[providers.<id>]` tables the loader left out (or, for a built-in, ignored)."""
    from .llm.providers import BUILTIN_PROVIDERS

    tables = document.get("providers")
    if not isinstance(tables, dict):
        return []
    loaded = getattr(config, "providers", None) or {}
    refused = []
    for provider_id, table in tables.items():
        provider_id = str(provider_id)
        builtin = BUILTIN_PROVIDERS.get(provider_id)
        if builtin is not None:
            kind = table.get("kind") if isinstance(table, dict) else None
            if not isinstance(table, dict) or (kind is not None and kind != builtin[0]):
                refused.append(provider_id)
        elif provider_id not in loaded:
            refused.append(provider_id)
    return refused


def _listing_key_file_problem(path: Path) -> str | None:
    """Why the model-listing key file is held wrongly, or `None`. Stats only."""
    try:
        metadata = os.lstat(path)
    except ValueError:
        # A NUL in the configured path; `record_report` runs this outside any
        # `try` at start-up.
        return "the configured path is not a usable path"
    except OSError:
        return None
    if not stat.S_ISREG(metadata.st_mode):
        return f"{path} is not a regular file"
    if stat.S_IMODE(metadata.st_mode) not in (0o400, 0o600):
        return f"{path} has mode {stat.S_IMODE(metadata.st_mode):04o}, not 0400 or 0600"
    if metadata.st_uid != os.geteuid():
        return f"{path} is not owned by this process's user"
    return None


def _listing_key_state(path: Path) -> tuple[bool, str | None]:
    """Whether the model-listing key file is held rightly and is non-empty,
    and why it is held wrongly, if it is. Stats only."""
    problem = _listing_key_file_problem(path)
    try:
        present = problem is None and path.is_file() and path.stat().st_size > 0
    except OSError:
        present = False
    return present, problem


def _cache_age(seconds: float) -> str:
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 172800:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


#: Model fields every brain's internal callers read (sleep cycle, triage, the
#: speech gate, review), checked in the namespace of `[brain] kind`.
_INTERNAL_MODEL_FIELDS = (
    ("[conversation] selection_model", ("conversation", "selection_model")),
    ("[speech_gate] model", ("speech_gate", "model")),
    ("[sleep_cycle] extraction_model", ("sleep_cycle", "extraction_model")),
    ("[sleep_cycle] curation_model", ("sleep_cycle", "curation_model")),
    ("[channel_sleep_cycle] extraction_model", ("channel_sleep_cycle", "extraction_model")),
    ("[developer.review] model", ("developer", "review", "model")),
    ("[money] classifier_model", ("money", "classifier_model")),
    ("[scheduler] confirmation_model", ("scheduler", "confirmation_model")),
    ("[security.outbound] url_classifier_model", ("security", "outbound", "url_classifier_model")),
    ("[traffic] review_model", ("traffic", "review_model")),
)
_SHOWN_MODEL_CHARS = 80


def _config_value(config: "Config", path: tuple[str, ...]) -> str:
    value = config
    for part in path:
        value = getattr(value, part, None)
    return value.strip() if isinstance(value, str) else ""


def _model_fields_to_check(config: "Config") -> list[tuple[str, str, str]]:
    """``(label, value, brain kind)`` for every configured model field a brain
    on this deployment would run, with an empty value left out."""
    brain = config.brain
    reachable = _reachable_kinds(config)
    fields: list[tuple[str, str, str]] = []
    if "claude_code" in reachable:
        fields.append(("[brain.claude_code] model", brain.claude_code.model, "claude_code"))
    if "claude_code" in reachable:
        fields.append(("[brain.claude_code] advisor_model", brain.claude_code.advisor_model, "claude_code"))
    if "native" in reachable:
        fields.append(("[brain.native] model", brain.native.model, "native"))
    base = getattr(brain, "kind", "")
    for label, path in _INTERNAL_MODEL_FIELDS:
        fields.append((label, _config_value(config, path), base))
    return [(label, (value or "").strip(), kind) for label, value, kind in fields if (value or "").strip()]


def _configured_model_findings(config: "Config", catalogue) -> tuple[list[str], list[str]]:
    """The Stage 5 arms of `models.catalogue`, through the resolver.

    FAIL for a configured model field that resolves to nothing on the brain
    that runs it. Two shapes are let through, because the brain sends them as
    written and they can work: a Claude-shaped id the catalogue does not list
    (a dated id, a model newer than the shipped file) is a WARN, and a native
    model is not checked while native's provider has no model list at all
    (the cache arms above report that). WARN for an alias that resolves to a
    deprecated model. Never raises.
    """
    from .brain._resolve import (
        BRAIN_NAMESPACES,
        Resolution,
        ResolveError,
        config_providers,
        native_provider_id,
        native_reach_ids,
        preferred_provider,
        resolve_selection,
    )
    from .brain._aliases import split_effort
    from .brain._roles import LEGACY_NAMESPACE, parse_alias_overrides
    from .brain.claude_code import _looks_canonical

    fails: list[str] = []
    warns: list[str] = []
    try:
        aliases = parse_alias_overrides(config.models.aliases, log=False)
        providers = config_providers(config)
        native_id = native_provider_id(config)
        reach = native_reach_ids(config)
    except Exception:  # noqa: BLE001 - a doctor check never raises
        return fails, warns

    warns.extend(_unlisted_provider_rows(config, reach))

    for label, value, kind in _model_fields_to_check(config):
        if kind == "native" and not native_id:
            continue
        shown = value[:_SHOWN_MODEL_CHARS]
        resolved = resolve_selection(
            value, catalogue, aliases=aliases, for_brain=kind,
            providers=providers, native_provider=native_id,
            native_reach=native_reach_ids(config),
        )
        if isinstance(resolved, Resolution):
            continue
        written = split_effort(resolved.target or value)[0]
        if kind == "native":
            if resolved.code in ("unknown", "ambiguous") and not catalogue.models(native_id):
                continue
        elif resolved.code == "unknown" and _looks_canonical(written):
            warns.append(f"{label} = {shown!r} is not in the catalogue; it is sent to the CLI as written")
            continue
        fails.append(f"{label} = {shown!r} resolves to no model: {resolved.message[:200]}")

    for name in aliases.names():
        for namespace in aliases.overrides.get(name, {}):
            effective = "anthropic" if namespace == LEGACY_NAMESPACE else namespace
            if effective not in BRAIN_NAMESPACES.values():
                continue
            resolved = resolve_selection(
                name, catalogue, aliases=aliases, namespace=effective,
                prefer_provider=preferred_provider(effective, config), providers=providers,
            )
            if isinstance(resolved, ResolveError) or resolved.info is None:
                continue
            if resolved.info.deprecated:
                warns.append(
                    f"[models.aliases] {name} ({namespace}) resolves to the deprecated {resolved.ref}"
                )
    return fails, warns


#: How many rooms or jobs pinned to an unlisted provider the detail names.
_SHOWN_UNLISTED_ROWS = 10


def _unlisted_provider_rows(config: "Config", reach: tuple[str, ...]) -> list[str]:
    """One WARN per room and scheduled job whose stored provider (D22) is not
    in `[brain.native] providers`, which runs on native's default provider
    instead. Rooms by token, jobs by owner and name. Reads the framework
    database read-only; nothing when it is absent. Never raises."""
    from contextlib import closing

    from .db import database_present

    db_path = getattr(config, "db_path", None)
    if not database_present(db_path):
        return []
    listed = set(reach)
    found: list[str] = []
    try:
        with closing(sqlite_util.connect_read_only(Path(db_path))) as conn:
            rooms = conn.execute(
                "SELECT token, provider FROM rooms WHERE provider IS NOT NULL AND provider != '' "
                "ORDER BY token"
            ).fetchall()
            jobs = conn.execute(
                "SELECT user_id, name, provider FROM scheduled_jobs "
                "WHERE provider IS NOT NULL AND provider != '' ORDER BY user_id, name"
            ).fetchall()
    except Exception as exc:  # noqa: BLE001 - a doctor check never raises
        return [f"the rooms' and jobs' providers could not be read ({type(exc).__name__})"]
    for token, provider in rooms:
        if provider not in listed:
            found.append(f"room {token}")
    for user_id, job_name, provider in jobs:
        if provider not in listed:
            found.append(f"job {user_id}/{job_name}")
    if not found:
        return []
    shown = ", ".join(found[:_SHOWN_UNLISTED_ROWS])
    if len(found) > _SHOWN_UNLISTED_ROWS:
        shown += f" and {len(found) - _SHOWN_UNLISTED_ROWS} more"
    return [
        f"{len(found)} room(s) or job(s) name a provider [brain.native] providers does not "
        f"list, and run on native's default provider instead: {shown}"
    ]


def _output_cap_findings(config: "Config", catalogue) -> list[str]:  # noqa: ANN001
    """Overrides whose ``output_cap`` is ignored (not a positive int, ``0`` being
    unset, or keyed by a bare id) or cut to the model's known output limit."""
    from .brain._resolve import native_provider_id

    def _is_int(value) -> bool:  # noqa: ANN001
        return isinstance(value, int) and not isinstance(value, bool)

    # By ref, since an OpenRouter id can spell a shipped model's ref.
    by_ref = {m.ref: m for m in catalogue.models()}
    ids = {m.id for m in by_ref.values()}
    warns: list[str] = []
    for key, override in catalogue.overrides.items():
        legacy = key in catalogue.legacy_override_keys
        if "output_cap" not in override or not (legacy or key in by_ref or key in ids):
            continue
        cap = override["output_cap"]
        if _is_int(cap) and cap == 0:
            continue
        where = f"[brain.native.model_overrides.{key!r}]" if legacy else f"[models.overrides.{key!r}]"
        if not _is_int(cap) or cap < 0:
            warns.append(f"{where} output_cap is not a positive whole number, so it is ignored")
            continue
        if legacy:
            info = catalogue.served_by(native_provider_id(config) or "", key)
        elif key in by_ref:
            info = by_ref[key]
        else:
            warns.append(f"{where} is not keyed by provider/id, so its output_cap is ignored")
            continue
        limit = info.max_output_tokens
        if _is_int(limit) and 0 < limit < cap:
            warns.append(f"{where} output_cap {cap} is above the model's output limit, so {limit} is the most sent")
    return warns


def check_models_catalogue(config: "Config", probe: bool) -> CheckResult:
    """The model catalogue: the shipped file, each provider's discovery cache,
    and the config that names models.

    OK with a summary (providers, models, how many a non-admin may pick, the
    oldest cache). FAIL for a family the default tiers name with no current
    model, a `[providers.<id>]` table the loader refused, a 401/403 on
    Anthropic's model list, a model-listing key file that is not a 0400/0600
    regular file owned by this user, and a configured model field that
    resolves to nothing (`_configured_model_findings`). WARN for a cache past
    twice its TTL, a discovering provider with no cache yet or whose last fetch
    failed, an Anthropic model the API lists with no shipped price, a renamed
    `[brain.native]` catalogue key, an override naming no model, an override's
    ``output_cap`` that is ignored or above the model's limit, a Claude id
    the catalogue does not list, and an alias resolving to a deprecated model.
    Reads the caches and the config file only; spawns nothing and
    opens no socket, so it is the same under `probe=False`. Names only, never
    a key or a cache body.
    """
    from .config import anthropic_listing_key_path
    from .llm import discovery
    from .llm.providers import build_providers

    name = "models.catalogue"
    fails: list[str] = []
    warns: list[str] = []
    notes: list[str] = []
    remedies: list[str] = []
    now = time.time()

    cache_dir = discovery.config_cache_dir(config)
    catalogue = discovery.catalogue_from_caches(config)

    for family in _REQUIRED_FAMILIES:
        if catalogue.latest(family) is None:
            fails.append(f"no current {family} model, so the {family!r} shortcut resolves to nothing")
            remedies.append(f"Run {_UPDATE_SCRIPT} or mark a {family} model current in anthropic_overrides.json.")

    document = _config_document(config)
    refused = _refused_provider_tables(config, document)
    if refused:
        fails.append("refused [providers] table(s): " + ", ".join(f"[providers.{p}]" for p in refused))
        remedies.append("`istota apply --check -f` on the config names why each table was refused.")

    native = (document.get("brain") or {}).get("native") if isinstance(document.get("brain"), dict) else None
    if isinstance(native, dict):
        for key, replacement in _RENAMED_CATALOGUE_KEYS.items():
            if key in native:
                warns.append(f"[brain.native] {key} is read for one release; write {replacement}")
                remedies.append("Move each renamed [brain.native] catalogue key to the setting named.")

    refs = set(catalogue.refs())
    ids = {m.id for m in catalogue.models()}
    for key in catalogue.overrides:
        if key in catalogue.legacy_override_keys:
            continue
        if key not in refs and key not in ids:
            warns.append(f"[models.overrides.{key!r}] names no model the catalogue has")
            remedies.append("Key each [models.overrides] entry by a provider/id the catalogue lists, or remove it.")
    cap_warns = _output_cap_findings(config, catalogue)
    if cap_warns:
        warns.extend(cap_warns)
        remedies.append(
            "Key each output_cap override by provider/id, with a positive whole number no "
            "higher than the model's max_output_tokens, or remove it to use [brain.native] max_tokens."
        )

    specs = build_providers(config)
    listing_path = anthropic_listing_key_path(config)
    listing_present, listing_problem = _listing_key_state(listing_path)
    if listing_problem:
        fails.append(f"the model-listing key file: {listing_problem}")
        remedies.append(f"Make {listing_path} a regular file, mode 0400 or 0600, owned by the daemon's user.")

    ages: list[float] = []
    for spec in specs.values():
        if not discovery.wants_discovery(spec, config):
            continue
        if spec.kind == "anthropic":
            if spec.id != "anthropic":
                continue
            if not listing_present:
                notes.append("Anthropic discovery off (no model-listing key file); the shipped list serves")
                continue
        doc = discovery.read_cache(cache_dir, spec.id) if cache_dir is not None else None
        if doc is None:
            warns.append(f"provider {spec.id} has no model cache yet; only its declared models are known")
            remedies.append(_DISCOVERY_REMEDY)
            continue
        fetched_at = doc.get("fetched_at")
        if isinstance(fetched_at, (int, float)):
            age = max(0.0, now - float(fetched_at))
            ages.append(age)
            ttl = float(spec.discover_ttl_hours or 0.0) * 3600
            if ttl > 0 and age > 2 * ttl:
                warns.append(f"provider {spec.id}'s model cache is {_cache_age(age)} old, past twice its TTL")
                remedies.append(_DISCOVERY_REMEDY)
        status = doc.get("last_status")
        error = doc.get("last_error")
        if spec.id == "anthropic" and status in (401, 403):
            fails.append(f"Anthropic's model list answered HTTP {status} to the model-listing key")
            remedies.append(
                "Replace the key in the istota_anthropic_listing_key file with a key from a "
                "zero-spend Console workspace."
            )
        elif error:
            warns.append(f"provider {spec.id}'s last model-list fetch failed ({error})")
            remedies.append(_DISCOVERY_REMEDY)

    unpriced = sorted(
        m.id for m in catalogue.models("anthropic") if m.price_source == "unknown" and not m.deprecated
    )
    if unpriced:
        warns.append(f"Anthropic lists {', '.join(unpriced)} with no shipped price; cost is estimated at zero")
        remedies.append(f"Run {_UPDATE_SCRIPT} and commit the result.")

    model_fails, model_warns = _configured_model_findings(config, catalogue)
    if model_fails:
        fails.extend(model_fails)
        remedies.append(
            "Name a model the catalogue lists: an alias, a provider/id reference or "
            "a bare id one provider lists (`!models` shows the aliases)."
        )
    if model_warns:
        warns.extend(model_warns)
        remedies.append("Point each alias at a current model, or name a current model where one is written.")

    from .brain._resolve import enabled_patterns, enabled_refs, unmatched_patterns

    patterns = enabled_patterns(config)
    if getattr(config.models, "enabled", None) is not None:
        unmatched = unmatched_patterns(catalogue, patterns)
        if unmatched:
            warns.append(
                "[models] enabled names patterns that match no model: "
                + ", ".join(repr(p) for p in unmatched[:10])
            )
            remedies.append(
                "Correct or remove those [models] enabled entries; a pattern is a glob "
                "over provider/id refs (`!models` as an admin lists them)."
            )
    enabled_count = len(enabled_refs(catalogue, patterns))
    model_count = len(catalogue.refs())
    summary = f"{len(specs)} providers, {model_count} models, {enabled_count} enabled"
    summary += f", oldest cache {_cache_age(max(ages))}" if ages else ", no discovery cache"
    if notes:
        summary += "; " + "; ".join(notes)
    if fails or warns:
        status = FAIL if fails else WARN
        detail = "; ".join(fails + warns) + f" ({summary})"
        remedy = " ".join(dict.fromkeys(remedies))
        return CheckResult(name, status, detail, remedy=remedy)
    return CheckResult(name, OK, summary)


def _caching_is_off_for(spec, model: str) -> bool:  # noqa: ANN001
    """An explicit `prompt_caching = false` on a model that needs cache marks."""
    from istota.llm.providers import kind_defaults

    needs_marks = kind_defaults(spec.kind, spec.base_url).marks_cache_points(model)
    return bool(model) and needs_marks and not spec.compat.marks_cache_points(model)


def check_native_brain(config: "Config", probe: bool) -> CheckResult:
    """The native brain names a provider, and that provider has a key.

    ``[brain.native] provider`` has no default (D18), so an unset or unknown
    provider is the first answer, through ``brain_unconfigured_reason``, the
    predicate routing reads. Then the key: the provider's own (from
    ``[providers.<id>] api_key`` or ``ISTOTA_PROVIDER_<ID>_API_KEY``), or a
    per-user ``provider_keys``/``<id>`` secret, which the executor overlays
    per task.

    **Two shapes resolve no key and are not defects**, and both WARN rather than
    FAIL, because a FAIL here is not inert: it reaches the start-up report, the
    scheduler's sweep and the ``self-check`` heartbeat, all of which alert on
    ``FAIL``. An endpoint on this machine (Ollama, vLLM, llama.cpp) takes no
    key, and an operator can authenticate through ``extra_headers`` instead,
    which the provider merges over the ``Authorization`` header it builds.

    Every legacy source still in use (``[brain.native] base_url`` and the rest
    of ``config.LEGACY_PROVIDER_SOURCES``) is named in the detail with what to
    write instead, since nothing says so at load (D20).

    SKIPs where ``native`` is not reachable, so it stays silent on the
    deployments it does not describe.
    """
    from istota.brain import brain_unconfigured_reason, native_provider_spec

    name = "runtime.native_brain"
    reachable = _reachable_kinds(config)
    if "native" not in reachable:
        return CheckResult(
            name,
            SKIP,
            "no task on this deployment can run the native brain "
            f"(reachable: {', '.join(sorted(reachable)) or 'none'})",
        )
    legacy = _legacy_native_sources(config)
    legacy_note = ""
    if legacy:
        moves = "; ".join(f"{row.source.removeprefix('env:')} -> {row.replacement}" for row in legacy)
        legacy_note = f"; legacy sources read for one release: {moves}"
    brain = getattr(config, "brain", None)
    # The predicate routing reads, filled by `resolve_process_auth`; in a
    # process that never resolved it (a check run at config load, a test) the
    # same native reason is computed directly, since it needs no CLI mode.
    reason = brain_unconfigured_reason("native", config)
    if reason is None and not getattr(config, "_cli_mode_resolved", False):
        from istota.llm.providers import native_provider_reason

        reason = native_provider_reason(config)
    spec = native_provider_spec(brain) if brain is not None and reason is None else None
    if reason is not None or spec is None:
        return CheckResult(
            name,
            FAIL,
            f"the native brain is reachable but not configured: "
            f"{reason or '[brain.native] provider names no configured provider'}{legacy_note}",
            remedy=(
                'Set [brain.native] provider = "<id>" (anthropic, openrouter, or a '
                "[providers.<id>] table of your own) and that provider's key."
            ),
        )
    variable = f"ISTOTA_PROVIDER_{spec.id.upper()}_API_KEY"
    if spec.inference_key:
        if _caching_is_off_for(spec, brain.native.model):
            in_legacy = any(row.source == "brain.native.prompt_caching" for row in legacy)
            table = "[brain.native]" if in_legacy else f"[providers.{spec.id}]"
            return CheckResult(
                name,
                WARN,
                f"provider {spec.id!r} has a key, but prompt caching is switched off and "
                f"{brain.native.model!r} caches only what a request marks, so every step of a "
                f"task pays for the whole prompt again{legacy_note}",
                remedy=f"Remove prompt_caching from {table}.",
            )
        return CheckResult(name, OK, f"provider {spec.id!r} has a key{legacy_note}")
    holders = _native_key_holders(config, spec.id)
    if holders:
        return CheckResult(
            name,
            OK,
            f"provider {spec.id!r}: a per-user provider_keys/{spec.id} secret is stored "
            f"for {holders} user(s){legacy_note}",
        )
    remedy = (
        f"Set {variable} (the stack secret {variable.lower()} for a built-in "
        f"provider), [providers.{spec.id}] api_key, or one per user with "
        f"`istota secret ensure --user <user> --service provider_keys --key {spec.id} --value-stdin`."
    )
    unresolved = f"provider {spec.id!r} has no API key from config, the environment or the secrets store"
    if spec.extra_headers:
        return CheckResult(
            name,
            WARN,
            f"{unresolved}; its extra_headers are set, so a credential may be "
            f"travelling there — this check cannot tell{legacy_note}",
            remedy=remedy,
        )
    if _native_endpoint_is_local(spec.base_url):
        return CheckResult(
            name,
            WARN,
            f"{unresolved}; its base_url names a local endpoint, which commonly "
            f"needs none{legacy_note}",
            remedy=remedy,
        )
    return CheckResult(
        name,
        FAIL,
        f"the native brain is reachable but {unresolved}{legacy_note}",
        remedy=remedy,
    )


def check_framework_db(config: "Config", probe: bool) -> CheckResult:
    """The framework DB opens, ``PRAGMA quick_check`` is clean, and it has a schema.

    Read-only on purpose. ``scheduler.check_db_health`` owns the ``REINDEX``
    self-repair; a diagnostic that silently mutated the thing it was diagnosing
    would make its own next answer meaningless.
    """
    import sqlite3

    from istota.maintenance.db_health import quick_check

    db_path = Path(config.db_path)
    if not db_path.exists():
        return CheckResult(
            "runtime.framework_db",
            WARN,
            f"{db_path} does not exist",
            remedy="Run `istota init` to create the framework database.",
        )
    try:
        # `sqlite_util.connect_read_only` carries the reason it opens `mode=rw`
        # and withholds the write with a pragma rather than opening `mode=ro`
        # (ISSUE-458). Deliberately not a `with`: a failure to *open* is
        # reported differently from a failure in the body below, and one block
        # cannot tell them apart.
        conn = sqlite_util.connect_read_only(db_path)
    except sqlite3.Error as exc:
        # `sqlite3.Error`, not `DatabaseError`: the helper runs a pragma inside
        # itself now, and `InterfaceError` is a sibling of `DatabaseError`
        # rather than a subclass, so the narrower catch could let one escape a
        # check that must never raise. `check_task_failure_rate` already
        # catches the wider class.
        return CheckResult(
            "runtime.framework_db",
            FAIL,
            f"{db_path} could not be opened: {exc}",
            remedy="Restore the database from a snapshot (`python -m istota.maintenance.db_restore`).",
        )
    try:
        issues = quick_check(conn)
        # Asked here, on the connection already open, because the property is
        # "has this file a schema" and file size is only a proxy for it
        # (ISSUE-412). SQLite reads a zero-length file as a valid empty
        # database, so `quick_check` returns no issues and this reported
        # `quick_check clean` about a file with nothing in it — but so does a
        # header-only 4096-byte file, which an interrupted `istota init` or a
        # bare `PRAGMA journal_mode=WAL` leaves behind, and a size test misses
        # that one entirely. The integrity/schema split stands: this is the
        # empty-file case, and whether a *populated* schema is missing the
        # table the daemon wants stays `check_task_failure_rate`'s.
        tables = conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        return CheckResult(
            "runtime.framework_db",
            FAIL,
            f"{db_path} failed quick_check: {exc}",
            remedy="Restore the database from a snapshot (`python -m istota.maintenance.db_restore`).",
        )
    finally:
        conn.close()
    if issues:
        return CheckResult(
            "runtime.framework_db",
            FAIL,
            f"{db_path}: quick_check reported {len(issues)} issue(s)",
            remedy=(
                "The scheduler's db-health sweep attempts a REINDEX; if it does not "
                "clear, restore from a snapshot (`python -m istota.maintenance.db_restore`)."
            ),
        )
    if not tables:
        # A file with no schema is always either uninitialised or the wrong
        # file — the state the not-exists branch above already warns about,
        # arriving one step later, with the same remedy. The size is reported
        # because it is the fact that separates the two ways to get here, and
        # a `stat` that fails omits it rather than falling through to `OK`.
        try:
            size = f"{db_path.stat().st_size} bytes, "
        except OSError:
            size = ""
        return CheckResult(
            "runtime.framework_db",
            WARN,
            f"{db_path}: {size}no schema",
            remedy="Run `istota init` to create the framework database.",
        )
    return CheckResult("runtime.framework_db", OK, f"{db_path}: quick_check clean")


def check_writable_dirs(config: "Config", probe: bool) -> list[CheckResult]:
    """The directories the daemon writes to exist and are writable.

    One result per directory, so a failure names which one rather than making an
    operator guess from a combined line.
    """
    candidates: list[tuple[str, Path | None]] = [
        ("temp_dir", Path(config.temp_dir)),
    ]
    try:
        candidates.append(("module_db_root", config.module_db_root()))
    except Exception as exc:  # noqa: BLE001 - a misconfigured module_data_dir raises
        candidates.append(("module_db_root", None))
        module_root_error = str(exc)
    else:
        module_root_error = ""
    if config.workspace_path is not None:
        candidates.append(("mount", Path(config.workspace_path)))

    results: list[CheckResult] = []
    for label, path in candidates:
        name = f"runtime.writable_dirs.{label}"
        if path is None:
            results.append(
                CheckResult(
                    name,
                    FAIL,
                    f"{label} could not be resolved: {module_root_error}",
                    remedy="Fix `module_data_dir`; it must not resolve under the Nextcloud mount.",
                )
            )
            continue
        if not path.exists():
            # Not a failure by itself: several of these are created on first
            # use. What matters is whether the *parent* would allow that.
            parent = path.parent
            if parent.is_dir() and os.access(parent, os.W_OK):
                results.append(
                    CheckResult(name, OK, f"{path} does not exist yet; {parent} is writable")
                )
            else:
                results.append(
                    CheckResult(
                        name,
                        FAIL,
                        f"{path} does not exist and {parent} is not writable",
                        remedy=f"Create {path} and make it writable by the daemon's user.",
                    )
                )
            continue
        if not os.access(path, os.W_OK):
            results.append(
                CheckResult(
                    name,
                    FAIL,
                    f"{path} is not writable",
                    remedy=f"chown/chmod {path} so the daemon's user can write to it.",
                )
            )
            continue
        results.append(CheckResult(name, OK, f"{path} is writable"))
    return results


def check_rclone_rc(config: "Config", probe: bool) -> CheckResult:
    """The Nextcloud mount's rc answers, takes its password and refuses a
    caller without it (#939).

    The tree watcher tells rclone over it which directories changed, which is
    what lets the mount keep its listings for ten minutes. Without it a change
    in Nextcloud still arrives, once the mount's cache has expired, so a
    missing or silent rc is a WARN. A password it refuses (the file replaced
    under a running mount) and an rc that answers with no password at all,
    which would let anything that reaches the socket write to the whole
    remote, are FAILs. Reason codes only, never a response body.
    """
    from istota.nextcloud import rclone_rc

    name = "nextcloud.rclone_rc"
    if not config.storage_is_nextcloud:
        return CheckResult(name, SKIP, "the workspace is not the Nextcloud mount")
    if _non_daemon_env_markers():
        return CheckResult(name, SKIP, "inside a task, which the rc is never bound into")
    if not rclone_rc.configured():
        return CheckResult(
            name, WARN,
            "the mount's rc is not bound into this process, so a change in Nextcloud "
            "reaches the TASKS.md poll, the CRON.md sync and the shared-file organizer "
            "within ten minutes rather than within the tree watcher's interval",
            remedy=(
                "Run `istota-stack update`, which reprovisions the VM: provision.sh writes "
                "/srv/app/istota/rclone-rc.env and restarts the mount, and istota-stack "
                "binds the rc into the daemon."
            ),
        )
    if not probe:
        return CheckResult(name, SKIP, "not probed")
    anonymous = rclone_rc.call("rc/noop", authenticate=False)
    if anonymous.ok:
        return CheckResult(
            name, FAIL, "the mount's rc answers without a password",
            remedy=(
                "mount-nextcloud.service must read /srv/app/istota/rclone-rc.env; "
                "re-run provision.sh, then `systemctl restart mount-nextcloud.service`."
            ),
        )
    answer = rclone_rc.call("rc/noop")
    if answer.ok:
        return CheckResult(name, OK, "the mount's rc answers and requires its password")
    if answer.reason in ("unauthorized", "no_credentials"):
        return CheckResult(
            name, FAIL, f"the mount's rc refused this process ({answer.reason})",
            remedy=(
                "The password rclone started with is not the one in "
                "/srv/app/istota/rclone-rc.env: restart the mount "
                "(`systemctl restart mount-nextcloud.service`)."
            ),
        )
    return CheckResult(
        name, WARN, f"the mount's rc did not answer ({answer.reason})",
        remedy=(
            "Check mount-nextcloud.service (`journalctl -u mount-nextcloud.service`); "
            "runtime.mount_liveness says whether the mount itself is up."
        ),
    )


def check_mount_liveness(config: "Config", probe: bool) -> CheckResult:
    """A configured workspace mount is actually mounted.

    A mount that dropped (an rclone mount, or a host folder shared into a VM)
    leaves a plain empty directory behind, which every path check above
    happily reports as fine while every read returns nothing. ``ismount`` is
    the only cheap way to tell the two apart.

    ``workspace_mount_path`` is set only when the workspace uses a real mount.

    A host folder shared into the local VM that went away is still a mount of
    the same type (Lima recreates a missing one empty), so where the host says
    the folder carries ``.istota-workspace`` the marker is checked too (row L1).

    A bind of a plain host directory is a mount point too, so a mount whose
    type nothing declares fails before ``ismount`` is asked (the entrypoint's
    rule, from ``lib/workspace_marker``).
    """
    mount = config.workspace_mount_path
    if mount is None:
        return CheckResult(
            "runtime.mount_liveness", SKIP, "no workspace_mount_path configured"
        )
    path = Path(mount)
    if undeclared_mount(mount, config.storage_is_nextcloud):
        return CheckResult(
            "runtime.mount_liveness",
            FAIL,
            f"{path} is configured as the workspace mount and nothing says what is "
            f"mounted there ({FSTYPE_ENV} is empty)",
            remedy=(
                "host.env and config.toml disagree: a config that names a workspace "
                "mount under STORAGE=local. Run `istota-stack setup --storage host-folder` "
                "or `--storage local` so the two agree, then restart the stack."
            ),
        )
    if os.path.ismount(path):
        if marker_required() and not marker_present(path):
            return CheckResult(
                "runtime.mount_liveness",
                FAIL,
                f"{path} is mounted but has no {MARKER_NAME}: the shared folder is not "
                "the one this install was set up with",
                remedy=(
                    "The folder on the host was renamed, moved, deleted or is on a volume "
                    "that is not connected, and an empty directory stands in for it. Put "
                    "it back where it was, then restart the stack."
                ),
            )
        return CheckResult("runtime.mount_liveness", OK, f"{path} is a mount point")
    return CheckResult(
        "runtime.mount_liveness",
        FAIL,
        f"{path} is configured as the workspace mount but is not a mount point",
        remedy=(
            "Check whatever mounts the workspace (the rclone unit for Nextcloud); "
            "a dropped mount leaves an empty directory that reads as an empty "
            "workspace."
        ),
    )


# How far `check_workspace_xattr` looks for a file to probe: a FUSE listing
# is a network round trip, so the walk is bounded in depth and in entries.
_XATTR_PROBE_DEPTH = 3
_XATTR_PROBE_ENTRIES = 200


def _first_file_under(root: Path) -> Path | None:
    """A regular file near the top of `root`, breadth-first and bounded."""
    level = [root]
    seen = 0
    for _ in range(_XATTR_PROBE_DEPTH):
        nxt: list[Path] = []
        for d in level:
            try:
                with os.scandir(d) as it:
                    for entry in it:
                        seen += 1
                        if seen > _XATTR_PROBE_ENTRIES:
                            return None
                        if entry.is_file(follow_symlinks=False):
                            return Path(entry.path)
                        if entry.is_dir(follow_symlinks=False):
                            nxt.append(Path(entry.path))
            except OSError:
                continue
        level = nxt
    return None


def check_workspace_xattr(config: "Config", probe: bool) -> CheckResult:
    """Extended-attribute calls on a workspace file fail cleanly, not with EIO.

    On the containerized shape the rclone workspace mount answered
    ``listxattr`` on every *file* with ``EIO`` (directories gave the expected
    ``ENOTSUP``), and ``shutil.copy2`` / ``cp -a`` / ``cp -p`` out of the
    workspace failed with it (#694). Istota's own copies no longer depend on
    xattrs, so this is a ``WARN``: what still breaks is shell work in a task.
    Probe-gated because it lists and stats on the mount, and a hung FUSE mount
    blocks those calls.
    """
    name = "runtime.workspace_xattr"
    mount = config.workspace_mount_path
    if mount is None:
        return CheckResult(name, SKIP, "no workspace_mount_path configured")
    if not probe:
        return CheckResult(name, SKIP, "probe disabled (the check reads the mount)")
    if not hasattr(os, "listxattr"):
        return CheckResult(name, SKIP, "listxattr is not available on this platform")
    path = Path(mount)
    if not os.path.ismount(path):
        return CheckResult(
            name, SKIP, f"{path} is not mounted; runtime.mount_liveness reports it"
        )
    # Users/ first: every user has files at its top, where Channels/ can hold
    # hundreds of directories with none and use up the walk's bound.
    users = path / "Users"
    sample = (_first_file_under(users) if users.is_dir() else None) or _first_file_under(path)
    if sample is None:
        return CheckResult(name, SKIP, f"no file found near the top of {path} to probe")
    try:
        os.listxattr(sample)
    except OSError as e:
        if e.errno in (errno.ENOTSUP, errno.ENODATA, errno.EINVAL):
            return CheckResult(name, OK, f"the mount does not support xattrs ({errno.errorcode[e.errno]})")
        code = errno.errorcode.get(e.errno or 0, str(e.errno))
        return CheckResult(
            name,
            WARN,
            f"listxattr on a workspace file fails with {code}, so `cp -a`, `cp -p` "
            "and shutil.copy2 out of the workspace fail",
            remedy=(
                "Istota's own copies avoid xattrs; for shell work, copy without "
                "-a/-p. Check the workspace FUSE mount (rclone, the kernel's "
                "FUSE module) for why it answers this way."
            ),
        )
    return CheckResult(name, OK, "listxattr on a workspace file succeeds")


# Where `check_workspace_mode` reads `self/mountinfo` from; tests point it at a
# directory holding a fake one.
_MOUNTINFO_PROC_ROOT = Path("/proc")


def check_workspace_mode(config: "Config", probe: bool) -> CheckResult:
    """The config's storage mode agrees with the mount the workspace is on.

    ``workspace_mount_path`` set means the workspace is a mount of the type the
    host declares (``ISTOTA_WORKSPACE_FSTYPE``, or ``fuse.rclone`` for the
    bot's Nextcloud files when nothing says; ``lib/workspace_marker``); unset
    means it is local. A hand-written config can say one while the disk says
    the other, and the two cases cost different things: a workspace on such a
    mount with the key unset runs with the mount checks off (FAIL, as the
    entrypoint refuses it), while the key set on another type is what the full
    and upgrade test tiers run on purpose (WARN, or OK under the entrypoint's
    testbed concession). Reads ``mountinfo`` only, never the mount itself, so
    no probe gate.
    """
    name = "runtime.workspace_mode"
    if config.workspace_path is None:
        return CheckResult(name, SKIP, "no workspace configured")
    text = mountinfo.read_mountinfo(_MOUNTINFO_PROC_ROOT)
    if text is None:
        return CheckResult(name, SKIP, "no /proc/self/mountinfo on this platform")
    workspace = os.path.normpath(str(config.workspace_path))
    mount = mountinfo.covering_mount(workspace, text)
    mountpoint, fstype = (mount.point, mount.fstype) if mount else ("/", "unknown")
    mount_key = config.workspace_mount_path
    if mount_key is None:
        declared = os.environ.get(FSTYPE_ENV, "").strip()
        if fstype == RCLONE_FSTYPE or (declared and fstype == declared):
            return CheckResult(
                name, FAIL,
                f"the workspace {workspace} is on the {fstype} mount {mountpoint}, "
                "but workspace_mount_path is not set, so it runs as a local "
                "workspace with the mount checks off",
                remedy=(
                    f'Set workspace_mount_path = "{mountpoint}" in config.toml, '
                    "or move the workspace off the mount."
                ),
            )
        return CheckResult(name, OK, f"local workspace at {workspace} ({fstype})")
    expected = expected_fstype(config.nextcloud_enabled)
    if not expected:
        return CheckResult(
            name, WARN,
            f"workspace_mount_path is set ({mount_key}) but neither [nextcloud] "
            f"url nor {FSTYPE_ENV} says what is mounted there",
            remedy=(
                "Remove workspace_mount_path if the workspace is local, set "
                "[nextcloud] url if it is the bot's Nextcloud files, or run "
                "`istota-stack setup --storage host-folder` for a host folder."
            ),
        )
    if fstype == expected:
        return CheckResult(name, OK, f"the workspace {workspace} is the {expected} mount {mountpoint}")
    concession = os.environ.get("ISTOTA_TESTBED_SHARED_VOLUME_WORKSPACE") == "1"
    if concession and mountpoint == workspace:
        return CheckResult(
            name, OK,
            f"the workspace {workspace} is a {fstype} mount of its own (test tier concession)",
        )
    if config.nextcloud_enabled:
        remedy = (
            "Start mount-nextcloud.service on the VM, or remove "
            "workspace_mount_path if the workspace is meant to be local."
        )
    else:
        remedy = (
            "Check what shares the folder into the VM, or remove "
            "workspace_mount_path if the workspace is meant to be local."
        )
    return CheckResult(
        name, WARN,
        f"workspace_mount_path is set but the workspace {workspace} is on "
        f"{mountpoint} ({fstype}), not the expected mount ({expected})",
        remedy=remedy,
    )


EGRESS_HOLD_ENV = "ISTOTA_EGRESS_HOLD"


def check_egress_hold(config: "Config", probe: bool) -> CheckResult:
    """Whether `istota-stack hold` keeps the stack's containers off the network.

    The hold is a host nft table this process cannot see, so `istota-stack`
    says it through ``ISTOTA_EGRESS_HOLD`` when it starts the daemon. WARN
    while it is on, because every check that reaches out (name resolution, the
    model, mail, Nextcloud) fails for that reason and not its own.
    """
    name = "runtime.egress_hold"
    if os.environ.get(EGRESS_HOLD_ENV, "").strip() != "1":
        return CheckResult(name, OK, "the stack is not held off the network", scope=DEPLOYMENT)
    return CheckResult(
        name, WARN,
        "the stack is held off the network (istota-stack hold): its containers "
        "reach nothing outside their own networks, so name resolution and every "
        "outside connection fail",
        remedy=(
            "Finish the checks after a restore "
            "(docs/how-to/operate/recover-a-lost-installation.md, \"Start it "
            "and check it\"), then run `istota-stack hold off` on the VM."
        ),
        scope=DEPLOYMENT,
    )


EGRESS_RULES_ENV = "ISTOTA_EGRESS_RULES"


def check_egress_rules(config: "Config", probe: bool) -> CheckResult:
    """Whether the VM's egress unit was active when the stack last started.

    The rules are on the host, where this process cannot see them, so
    `istota-stack` says it through ``ISTOTA_EGRESS_RULES``. Without the unit it
    leaves out the containers the rules hold (`egress_gated_services`).
    """
    name = "runtime.egress_rules"
    said = os.environ.get(EGRESS_RULES_ENV, "").strip()
    if said == "1":
        return CheckResult(name, OK, "the machine's egress rules were in when the stack started", scope=DEPLOYMENT)
    if said == "private":
        return CheckResult(
            name, FAIL,
            "HOST_PRIVATE_BLOCK or HOST_PRIVATE_ALLOW in host.env was not valid when the "
            "stack started, so the containers reach no address in the local network",
            remedy=(
                "On the VM: `journalctl -u istota-devbox-egress` names the value. Correct it, "
                "run `systemctl restart istota-devbox-egress`, then `istota-stack up`."
            ),
            scope=DEPLOYMENT,
        )
    if said != "0":
        return CheckResult(name, SKIP, "istota-stack did not start this, so nothing says", scope=DEPLOYMENT)
    return CheckResult(
        name, FAIL,
        "istota-devbox-egress.service was not active when the stack started, so the "
        "firewall's rules may not be in: the browser is not started, nor nginx behind "
        "a proxy, nor the public address's tunnel, and a devbox can reach the local network",
        remedy=(
            "On the VM: `systemctl status istota-devbox-egress` says why. Correct that, "
            "then run `istota-stack up`."
        ),
        scope=DEPLOYMENT,
    )


VPN_KEY_SET_ENV = "ISTOTA_VPN_KEY_SET"
VPN_PRESHARED_KEY_SET_ENV = "ISTOTA_VPN_PRESHARED_KEY_SET"

_VPN_DOWN_REMEDY = (
    "Run `istota-stack vpn status` on the VM: it says whether the VPN's container "
    "runs and what it last logged. A container that keeps restarting usually has a "
    "country, city or relay in [vpn] that the provider does not list. One that runs "
    "without a tunnel usually has a key or an address from another provider or "
    "device, or a key that is in use elsewhere."
)


def vpn_needed_keys(vpn) -> list[tuple[str, str]]:
    """The keys `[vpn]` cannot connect without, as (variable, secret file)."""
    needed = [(VPN_KEY_SET_ENV, "istota_vpn_wireguard_private_key")]
    if vpn.provider == "airvpn":
        needed.append((VPN_PRESHARED_KEY_SET_ENV, "istota_vpn_wireguard_preshared_key"))
    return needed


def _names(names: Collection[str]) -> str:
    """``a``, ``a and b``, ``a, b and c``."""
    *most, last = names
    return f"{', '.join(most)} and {last}" if most else last


def _vpn_exits_called(names: Collection[str]) -> str:
    return f"the VPN exit{'s' if len(names) > 1 else ''} {_names(names)}"


_VPN_RELAYS_REMEDY = (
    "Correct the relays in [vpn.exits]: `istota-stack vpn status` on the VM names those that "
    "the provider no longer has. An exit with two relays or more survives the loss of one."
)
_VPN_PLACE_REMEDY = (
    "Correct the place in [vpn.exits] to a country, or a city in it, where Mullvad has servers."
)
_VPN_RENTED_PLACE_REMEDY = (
    "Name another place in [vpn.exits], or set owned_only = false in [vpn] to use servers that Mullvad rents."
)
_VPN_SILENT_PLACE_REMEDY = (
    "Run the check again later. If it stays, name another place in [vpn.exits]: `istota-stack vpn status` "
    "on the VM shows the relays that this one has now."
)
_VPN_LIST_REMEDY = (
    "`istota-stack up` on the VM fetches a new list of Mullvad's servers, and says why when it cannot."
)
#: The host fetches a new list once a day.
_VPN_LIST_OLD_SECONDS = 3 * 86400


def _vpn_needs_list(wanted, owned_only: bool) -> bool:
    from istota.sandbox.vpn_route import Place

    return isinstance(wanted, Place) or bool(owned_only and wanted)


def _vpn_relay_list(route):
    """The published list, or None when there is none or no exit's relays depend on it.
    It is not read then, since a missing one is no fault and would be logged."""
    from istota.sandbox.vpn_route import read_relays

    needed = any(_vpn_needs_list(wanted, route.owned_only) for _, wanted in route.exits)
    return read_relays() if needed else None


def _vpn_no_relay_remedy(wanted, owned_only: bool, known) -> str:
    from istota.sandbox.vpn_route import Place, choose_relays

    if known is None and _vpn_needs_list(wanted, owned_only):
        return _VPN_LIST_REMEDY
    if not isinstance(wanted, Place):
        return _VPN_RELAYS_REMEDY
    if owned_only and choose_relays(wanted, False, known):
        return _VPN_RENTED_PLACE_REMEDY
    return _VPN_PLACE_REMEDY


def _vpn_list_concerns(known) -> list[tuple[str, str]]:
    """The list's age. A missing one is the reason an exit has no relay, and a time
    ahead of now, after the clock was set back, says no age: the host replaces both."""
    age = time.time() - known.fetched_at if known is not None else 0
    if age <= _VPN_LIST_OLD_SECONDS:
        return []
    return [(
        f"the list of mullvad's servers is {int(age // 86400)} days old, so a VPN exit may use one that is gone",
        _VPN_LIST_REMEDY,
    )]


def _vpn_exit_settings_concerns(vpn, route, known) -> list[tuple[str, str]]:
    """What in the named exits' settings makes reads fail, as (detail, remedy).
    ``route`` is ``vpn``'s own and ``known`` the list its exits choose from."""
    from istota.config import VPN_EXITS_PROVIDER, without_wireguard_keys
    from istota.sandbox.vpn_route import DEFAULT_EXIT, why_no_relay

    if not (vpn.exits or vpn.host_exits):
        return []
    if vpn.provider != VPN_EXITS_PROVIDER:
        return [(
            f"named exits need provider {VPN_EXITS_PROVIDER}, so what is read through them fails",
            "Take exits and host_exits out of [vpn], or use that provider.",
        )]
    concerns = []
    empty: dict[tuple[str, str], list[str]] = {}
    for name, wanted in route.exits:
        why = why_no_relay(wanted, route.owned_only, known)
        if why:
            # Of an exit that names nothing, the sentence has said it all.
            said = f": {without_wireguard_keys(why)}" if wanted else ""
            empty.setdefault((said, _vpn_no_relay_remedy(wanted, route.owned_only, known)), []).append(name)
    for (said, remedy), names in empty.items():
        have, them = ("have", "them") if len(names) > 1 else ("has", "it")
        concerns.append((
            f"{_vpn_exits_called(names)} {have} no relay, so what is read through {them} fails{said}", remedy,
        ))
    lost = [host for host, name in vpn.host_exits.items() if name != DEFAULT_EXIT and name not in vpn.exits]
    if lost:
        have, their = ("have", "their") if len(lost) > 1 else ("has", "its")
        concerns.append((
            f"{_names(lost)} {have} no exit in [vpn.exits], so {their} reads fail",
            "Name an exit of [vpn.exits], or default, for each host in [vpn.host_exits].",
        ))
    return concerns


def _vpn_exit_findings(route, chosen, readings) -> tuple[list[str], list[tuple[str, str]]]:
    """What each named exit's `vpn_exit.Reading` says: the ones that work, with the
    relay of one that is not its first, and the concerns. Exits that failed alike share one.
    ``chosen`` is the relays each had before it was asked."""
    from istota.sandbox import vpn_exit
    from istota.sandbox.vpn_route import Place

    places = {name for name, wanted in route.exits if isinstance(wanted, Place)}
    working: list[str] = []
    concerns: list[tuple[str, str]] = []
    failed: dict[str, list[str]] = {}
    for name, reading in readings.items():
        found, relays = reading.exit, chosen[name]
        if found is not None and found.relay not in relays:
            # The list may have been replaced in between.
            relays = route.relays_of(name)
        if found is None:
            failed.setdefault(reading.reason, []).append(name)
        elif found.relay in relays:
            # `relay_order` comes to a relay only after those before it failed.
            silent = relays[:relays.index(found.relay)]
            working.append(name + (f" by {found.relay} (no answer from {', '.join(silent)})" if silent else ""))
        else:
            left = (
                f"left by {found.relay}, which is not one of its relays" if found.relay
                else f"left from {found.address}, which was not reported to be a relay"
            )
            concerns.append((
                f"the VPN exit {name} {left}",
                "Sites read by that exit see another place than its settings say. "
                + ("Name another place in [vpn.exits]." if name in places
                   else "Give it other relays in [vpn.exits]."),
            ))
    for reason, names in failed.items():
        called, them = _vpn_exits_called(names), "them" if len(names) > 1 else "it"
        if reason == "no_relay":
            remedies = [_VPN_SILENT_PLACE_REMEDY if name in places else _VPN_RELAYS_REMEDY for name in names]
            concerns.append((
                f"no relay of {called} answered, so what is read through {them} fails",
                " ".join(dict.fromkeys(remedies)),
            ))
        elif reason == "relays_not_found":
            concerns.append((
                f"no address was found for any relay of {called}, so what is read through {them} fails: "
                "the resolver may drop private addresses",
                "The names of the relays' proxies, under relays.mullvad.net, have addresses in 10.124.0.0/16. "
                "Let this server's resolver answer with those, or use another resolver. If it does, "
                "`istota-stack vpn status` on the VM names relays that the provider no longer has.",
            ))
        else:
            concerns.append((
                f"{called} could not be checked: {vpn_exit.REASONS[reason]}",
                "Run the check again later. If it stays, the daemon's log says which relay did not answer.",
            ))
    return working, concerns


def check_vpn(config: "Config", probe: bool) -> CheckResult:
    """Whether the `[vpn]` tunnel works, and where web reads leave from.

    The container and the keys are out of this process's sight, so it asks
    `istota-stack` for the keys (two variables) and the proxy for the rest. A
    FAIL never means that listed hosts are read directly: they fail.

    Where the host watches the VPN (`vpn_state.watched`), a VPN that is down is a
    WARN: the scheduler tells the admins once the host suspends it, and a FAIL
    here would tell them again.

    Each named exit is asked too, beside the direct read and in its time, and only
    once the VPN itself works: without it every one of them fails.
    """
    from istota.sandbox import vpn_exit, vpn_state
    from istota.sandbox.vpn_route import VPN_PROXY, choose_relays, through_exit

    name = "runtime.vpn"
    vpn = config.vpn
    if not vpn.enabled:
        return CheckResult(name, OK, "the VPN is off, and web reads leave from this server's own address")
    if not vpn.uses:
        # Nothing fails with it, so its own state is no reason for an alert.
        return CheckResult(
            name, WARN, "the VPN is on and nothing uses it, so every website is read directly",
            remedy="Name what uses it in [vpn] uses, or set enabled = false.",
        )
    held = os.environ.get(EGRESS_HOLD_ENV, "").strip() == "1"
    outage = vpn_state.read_state()
    # On a held stack nothing goes out, whatever the suspension says.
    if outage is not None and outage.suspended and vpn.in_use() and not held:
        return CheckResult(
            name, WARN, f"the VPN is suspended: {outage.reason.rstrip('.')}. {vpn_state.reads_now(outage)}",
            remedy=vpn_state.next_try(outage),
        )

    def down(detail: str, remedy: str) -> CheckResult:
        if vpn_state.watched() and vpn.in_use():
            return CheckResult(name, WARN, f"{detail}. The host checks the VPN every minute", remedy=remedy)
        return CheckResult(name, FAIL, detail, remedy=remedy)

    problem = vpn.problem()
    if problem:
        return down(
            f"the VPN is on and cannot start, so reads of its sites fail: {problem}",
            remedy="Correct [vpn] on Admin > Configuration, or set enabled = false.",
        )
    missing = [
        secret for variable, secret in vpn_needed_keys(vpn)
        if os.environ.get(variable, "").strip() != "1"
    ]
    if missing:
        if _non_daemon_env_markers():
            return CheckResult(name, SKIP, "a task's environment does not say whether the VPN's keys are set")
        return down(
            f"the VPN is on and has no key, so reads of its sites fail: {' and '.join(missing)} not set",
            remedy="Set the key on Admin > Configuration, or in that file under secrets/ "
                   "followed by `istota-stack up`.",
        )

    concerns: list[tuple[str, str]] = []
    if not vpn.in_use():
        concerns.append((
            "no site is set to use the VPN",
            "List the sites in [vpn] hosts, or set all_sites = true.",
        ))
    if vpn.provider != "custom" and not (vpn.countries or vpn.cities or vpn.relays):
        concerns.append((
            "the exit can be in any country, because no country, city or relay is set",
            "Set [vpn] countries.",
        ))
    # Any part's route has the exits.
    route = vpn.route(vpn.uses[0])
    known = _vpn_relay_list(route)
    concerns += _vpn_exit_settings_concerns(vpn, route, known)
    concerns += _vpn_list_concerns(known)

    def answer(detail: str) -> CheckResult:
        if not concerns:
            return CheckResult(name, OK, detail)
        return CheckResult(
            name, WARN, "; ".join([detail, *(said for said, _ in concerns)]),
            remedy=" ".join(dict.fromkeys(remedy for _, remedy in concerns)),
        )

    if not probe:
        if concerns:
            return answer("the tunnel was not probed")
        return CheckResult(name, SKIP, "the tunnel was not probed")
    if held:
        return CheckResult(
            name, WARN, "the stack is held off the network (istota-stack hold), the VPN with it, "
            "so reads of its sites fail",
            remedy="`istota-stack hold off` on the VM lifts the hold.",
        )

    through = vpn_exit.read_exit(VPN_PROXY)
    if through.reason == "unreachable":
        return down(
            f"{vpn_exit.REASONS[through.reason]}, so reads of its sites fail",
            remedy=_VPN_DOWN_REMEDY,
        )
    if through.reason == "not_asked":
        return CheckResult(
            name, WARN, f"the VPN runs, and its exit is not known: {vpn_exit.REASONS[through.reason]}",
            remedy="Check that this server can resolve names, then run the check again.",
        )
    if through.reason == "no_answer":
        return CheckResult(
            name, WARN, "the VPN opened a connection, and its exit is not known: "
            f"{vpn_exit.REASONS[through.reason]}",
            remedy="That service may be down. Run the check again later; if it stays, "
                   "`istota-stack vpn status` on the VM shows the VPN's own state.",
        )
    chosen = {name: choose_relays(wanted, route.owned_only, known) for name, wanted in route.exits}
    named = [name for name, relays in chosen.items() if relays] if through.exit is not None else []
    # "" is no exit's name.
    readings = vpn_exit.read_at_once({"": None, **{name: through_exit(route, name) for name in named}})
    direct = readings.pop("")
    if through.exit is None:
        if not vpn_exit.is_down(through, direct):
            return CheckResult(
                name, WARN, f"the exit is not known: {vpn_exit.EXIT_HOST} was not reached through the VPN, "
                "nor directly",
                remedy="That service or this server's own connection may be down. Run the check again later, "
                       "and `istota-stack vpn status` on the VM for the VPN's own state.",
            )
        return down(
            f"{vpn_exit.REASONS[through.reason]}, which answers directly: the tunnel is down, "
            "and reads of its sites fail",
            remedy=_VPN_DOWN_REMEDY,
        )

    found = through.exit
    if direct.exit is not None and direct.exit.address == found.address:
        return CheckResult(
            name, FAIL, f"reads through the VPN leave from this server's own address, {found.address}",
            remedy="Check [vpn] provider and endpoint: the server they name leaves from this same address.",
        )
    place = found.place()
    detail = f"the VPN's exit is {found.address}"
    detail += f" in {place}" if place else ", whose city and country were not reported"
    if found.relay:
        detail += f", through the relay {found.relay}"
    if direct.exit is None:
        detail += " (this server's own address could not be read to compare)"
    # `relays` wins over countries, and a custom server is where it is.
    if vpn.countries and not vpn.relays and vpn.provider != "custom" and found.country:
        if found.country.casefold() not in {country.casefold() for country in vpn.countries}:
            concerns.append((
                f"{found.address} is not in {' or '.join(vpn.countries)}",
                "Location databases are sometimes wrong about a VPN's address, and spell countries "
                "differently. If a site still refuses this exit, run `istota-stack vpn rotate` on the VM.",
            ))
    working, failing = _vpn_exit_findings(route, chosen, readings)
    if working:
        detail += f"; named exits that work: {', '.join(working)}"
    concerns += failing
    return answer(detail)


def _device_of(path: Path) -> int | None:
    """``st_dev`` of `path`, or of its nearest existing ancestor.

    The backup destination is created on the first run, so before then the
    question is answered by the directory it will be made in.
    """
    current = Path(os.path.abspath(path))
    while True:
        try:
            return os.stat(current).st_dev
        except FileNotFoundError:
            if current.parent == current:
                return None
            current = current.parent
        except OSError:
            return None


def check_backups_off_volume(config: "Config", probe: bool) -> CheckResult:
    """The database snapshots are not on the volume they are meant to survive.

    `db_backup._destination_is_durable` deliberately does not refuse a
    same-volume destination: on the Docker stack `/data/db` and
    `/data/workspace` share one state directory, so refusing would stop every
    backup on every local install. A snapshot there still protects against a
    corrupted database file; it does not protect against losing the volume,
    and this check is where that is said. Under a workspace mount (the
    Nextcloud mount, or a host folder shared into the VM) the workspace is the
    off-host target, so sharing a device with it is the point and only the
    database's device is compared.
    """
    from istota.maintenance.db_backup import backup_destination

    name = "backups.off_volume"
    if not config.scheduler.db_backup_enabled:
        return CheckResult(name, SKIP, "database backups are disabled")
    dest = backup_destination(config)
    if dest is None:
        return CheckResult(name, SKIP, "no backup destination (no workspace and no db_backup_dir)")
    dest_dev = _device_of(dest)
    if dest_dev is None:
        return CheckResult(name, WARN, f"cannot stat the backup destination {dest}",
                           remedy="Check that the backup directory's parent exists and is readable.")
    shared = []
    if _device_of(config.db_path.parent) == dest_dev:
        shared.append(f"the database ({config.db_path.parent})")
    if (
        config.workspace_path is not None
        and config.workspace_mount_path is None
        and _device_of(config.workspace_path) == dest_dev
    ):
        shared.append(f"the workspace ({config.workspace_path})")
    if not shared:
        return CheckResult(name, OK, f"backups go to {dest}, on a volume of their own")
    return CheckResult(
        name, WARN,
        f"backups go to {dest}, on the same volume as " + " and ".join(shared)
        + ": they survive a corrupted database file but not the loss of the volume",
        remedy=(
            "Back up that disk itself (/srv/app/istota/data on the VM), or set "
            "[scheduler] db_backup_dir to a directory on another disk."
        ),
    )


def check_backups_stack_files(config: "Config", probe: bool) -> CheckResult:
    """A restore from the workspace would find the stack's settings (#1354).

    `.env` and `host.env` are the host's, so `istota-stack` copies them into
    `Backups/config/`, not the daily backup, and nothing else would say they
    are missing until a restore. Read through `workspace_restore.stack_files`,
    so the answer is the restore's own. Probe-gated because it reads the
    mount. Names and a date only: the files hold the hostname and addresses.
    """
    from istota.maintenance import db_backup
    from istota.maintenance.workspace_restore import Refusal, stack_files

    name = "backups.stack_files"
    mount = config.workspace_mount_path
    if mount is None or config.workspace_path is None:
        return CheckResult(name, SKIP, "the workspace is not a mount, so its backups hold no stack settings")
    if not probe:
        return CheckResult(name, SKIP, "probe disabled (the check reads the mount)")
    if db_backup._mount_problem(config, db_backup._resolve_or_none(mount) or Path(mount)):
        return CheckResult(name, SKIP, "the workspace is not mounted; runtime.mount_liveness reports it")
    remedy = "Run `sudo istota-stack up` on the machine, which copies them."
    try:
        date, files = stack_files(Path(config.workspace_path), "9999-12-31")
    except (Refusal, OSError) as exc:
        return CheckResult(name, WARN, f"a restore would refuse the copies of the stack's settings: {exc}",
                           remedy=remedy)
    missing = [n for n in (db_backup.STACK_ENV_COPY, db_backup.HOST_ENV_COPY) if n not in files]
    if missing:
        return CheckResult(
            name, WARN,
            f"no {' or '.join(missing)} in the workspace's Backups/config: a restore would leave the "
            "hostname, the ingress and the TLS settings to be typed in by hand",
            remedy=remedy,
        )
    return CheckResult(name, OK, f"the stack's settings are in the workspace's Backups/config/{date}")


# `runtime.workspace_disk` thresholds: WARN below either free-space floor,
# FAIL below the last one.
_DISK_WARN_FRACTION = 0.10
_DISK_WARN_BYTES = 2 * 1024**3
_DISK_FAIL_FRACTION = 0.02


def check_workspace_disk(config: "Config", probe: bool) -> CheckResult:
    """The local workspace's volume has room left.

    SKIPs under the Nextcloud mount: `statvfs` there reports the cache disk
    rclone writes to, not the Nextcloud quota the files count against.
    """
    name = "runtime.workspace_disk"
    if config.workspace_path is None:
        return CheckResult(name, SKIP, "no workspace configured")
    if config.storage_is_nextcloud:
        return CheckResult(name, SKIP, "the workspace is the Nextcloud mount; its quota is Nextcloud's")
    return _disk_room(
        name,
        config.workspace_path,
        remedy=(
            "Free space on that volume or grow it. On the Docker stack it also holds "
            "the databases and their snapshots (/srv/app/istota/data)."
        ),
    )


def check_data_disk(config: "Config", probe: bool) -> CheckResult:
    """The disk holding the databases has room left.

    The check `runtime.workspace_disk` cannot be under the Nextcloud mount. On the
    VM the state directory shares a disk with Docker's images, layers and volumes,
    which a container cannot see, so this is how their growth gets noticed.
    """
    name = "runtime.data_disk"
    if config.db_path is None:
        return CheckResult(name, SKIP, "no database configured")
    return _disk_room(
        name,
        config.db_path.parent,
        remedy=(
            "Free space on that disk or grow it. On a VM `istota-stack reclaim` lists "
            "what the stack left behind there, and `docker system df` what Docker holds."
        ),
    )


def _disk_room(name: str, path: Path, remedy: str) -> CheckResult:
    try:
        st = os.statvfs(path)
    except OSError as e:
        return CheckResult(name, WARN, f"cannot stat {path}: {e.strerror}",
                           remedy="Check that the directory exists and is readable.")
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    if total <= 0:
        return CheckResult(name, SKIP, f"{path} reports no size")
    fraction = free / total
    detail = (
        f"{free / 1024**3:.1f} GiB free of {total / 1024**3:.1f} GiB "
        f"({fraction:.0%}) on the volume holding {path}"
    )
    if fraction < _DISK_FAIL_FRACTION:
        return CheckResult(name, FAIL, detail, remedy=remedy)
    if fraction < _DISK_WARN_FRACTION or free < _DISK_WARN_BYTES:
        return CheckResult(name, WARN, detail, remedy=remedy)
    return CheckResult(name, OK, detail)


def _session_log_tree(root: Path) -> tuple[int, int]:
    """``(jsonl file count, bytes)`` in the log tree, du-style.

    ``du.tree`` measurement because that is what the sweep measures with, and
    over the same **set** it measures: the per-user directories, which are the
    first-level subdirectories of the root, at any depth within each. A file
    sitting directly in the root is in no user's directory, so the sweep's
    ceiling never sees it and neither does this — otherwise a stray file would
    inflate the figure reported against the ceiling relative to the figure the
    ceiling is actually compared with.

    A directory that cannot be read is skipped and its bytes go unreported;
    saying so in the detail line is the sweep's job (it counts them) and this is
    a size for an operator to read.
    """
    count = 0
    total = 0
    for user_dir in du.first_level_dirs(root):
        for full, info in du.iter_tree(user_dir):
            total += du.entry_bytes(info)
            if full.endswith(".jsonl"):
                count += 1
    return count, total


def _native_is_reachable(config: "Config") -> bool:
    """Whether any task on this deployment could run on the native brain.

    Not ``brain.kind == "native"``. A ``claude_code`` primary with ``fallback =
    "native"`` runs the native harness — and therefore its session-log writer —
    on every availability failover, and a ``source_type_overrides`` entry does
    the same for a whole class of task. ``brain/native.py`` builds the writer
    from ``config.brain.native.session_log`` alone and consults ``kind``
    nowhere, so a check gated on ``kind`` would SKIP on exactly the mixed-brain
    deployment nobody would think to look at.

    The scheduler's step 7b makes the stronger version of this argument and
    consults no brain kind at all, because a directory on disk outlives the
    routing that filled it. The check keeps a gate only so a deployment that has
    never run the native brain is not told about a directory it has no reason to
    have.
    """
    brain = config.brain
    if getattr(brain, "kind", "") == "native":
        return True
    if getattr(brain, "fallback", "") == "native":
        return True
    overrides = getattr(brain, "source_type_overrides", None) or {}
    return "native" in overrides.values()


# The two ways this check can open a finding, and they are not
# interchangeable. The first asserts an exposure; the second says the run could
# not establish whether there is one. Composing an unestablished answer under
# the first prefix produced a sentence that contradicted itself — "the logs are
# unbound rather than masked — whether bubblewrap works here was not probed" —
# and read, on a correctly masked deployment, as a claim the transcripts were
# exposed.
_MASK_EXPOSED = "the logs are unbound rather than masked"
_MASK_UNKNOWN = "whether the logs are masked could not be established"


def _session_log_mask_finding(config: "Config", log_dir: Path, probe: bool) -> str:
    """"" when the sandbox's database mask covers ``log_dir``, else the finding.

    Returns the whole finding sentence, prefix included, rather than a bare
    reason: the prefix depends on which axis produced it, and only this
    function knows that. See `_MASK_EXPOSED` / `_MASK_UNKNOWN`.

    **Two axes, and both are reported.** Whether a mask is emitted at all, and
    where it would land if it were. They are independent — a config with the
    sandbox off and its database in the workspace fails both at once — and neither pre-empts the other, because an
    operator who reads one reason and fixes it would otherwise be told nothing
    about the second and would still have unmasked transcripts. Availability
    leads: whether a mask exists outranks where it would go.

    **The availability axis is ``effective_sandboxing``, not ``sandbox_enabled``**
    (ISSUE-381). The flag is what the operator asked for; the predicate is what
    they got, and the two diverge on the shipped Docker stack —
    ``docker-compose.yml`` grants neither ``seccomp:unconfined`` nor
    ``systempaths=unconfined``, so the bwrap probe fails, ``build_bwrap_cmd``
    never runs and no mask is emitted while the flag still reads true. Reading
    the flag alone reported a tmpfs mask protecting the transcripts on the one
    multi-user shape where every task runs with the daemon's own filesystem
    access.

    **This asks ``_mask_dir``'s own question rather than a copy of it.** "Is the
    resolved directory under ``db_path.parent``" is the tempting predicate and it
    is wrong in the one case that matters: it answers True on a config whose
    ``db_path.parent`` *is* the workspace, ``mask_shadowed_by``
    is non-empty and the mask is refused — so the check would report the
    property holding while the directory sat outside every mask. That is the
    ``map_basemap`` two-consumers failure, which is why ``mask_shadowed_by``
    was lifted out of the sandbox builder's closure instead of restated here.

    The reasons are joined with ``", and "`` rather than a semicolon because
    the caller joins *findings* with ``"; "``: one separator per nesting level,
    or a reader cannot tell which clause belongs to which finding.

    Never raises. It runs on the daemon's start-up path, and a config that makes
    a path comparison throw must come back as a finding.
    """
    reasons: list[str] = []
    established = False

    available, why = _sandbox_mask_availability(config, probe)
    if why:
        reasons.append(why)
        established = available is False

    shape = _session_log_mask_shape_reason(config, log_dir)
    if shape:
        reasons.append(shape)
        established = True

    if not reasons:
        return ""
    prefix = _MASK_EXPOSED if established else _MASK_UNKNOWN
    return f"{prefix} — " + ", and ".join(reasons)


#: Set in a task's environment by ``task_env.build_task_runtime``, and only
#: where the sandbox was really in force. So a process carrying it is *inside* a
#: bubblewrap namespace — one carrying ``--unshare-user --disable-userns``
#: wherever bwrap supports them, which is what stops a second namespace being
#: created in there.
_IN_SANDBOX_MARKER = "ISTOTA_SANDBOXED"


def _sandbox_probe_is_nested() -> bool:
    """Would a bwrap probe in this process be a nested one, and so unanswerable."""
    return bool(os.environ.get(_IN_SANDBOX_MARKER))


def _deployment_sandboxing(
    config: "Config", probe: bool,
) -> tuple[bool | None, str]:
    """Is the sandbox in force *on this deployment*, in three states.

    ``(True, "")`` it is; ``(False, "")`` it is not; ``(None, reason)`` this run
    could not establish which. The three consumers below each phrase their own
    sentence around ``reason`` and read the bool in their own direction, but the
    question and the way it is asked are one thing and live here: three copies
    of the probe-versus-memo rule is the ``map_basemap`` two-consumers failure
    waiting to happen, and the copies had already drifted into three spellings
    of the same "could not be determined".

    **The nested arm is the one that earns the function**, and it is the shape
    ``check_skill_model_credential``'s value arm already answers for a
    credential: a check reading the current process while its subject is the
    daemon. ``effective_sandboxing`` asks whether *this* process can build a
    namespace, which is the right question for the executor and the wrong one
    for a diagnostic: run from inside a task's own sandbox the probe
    fails with ``ENOSPC`` on the nesting depth — the task's namespace carries
    ``--disable-userns`` — so the check reported that every task runs
    unsandboxed, from inside a demonstrably sandboxed one, and ``istota doctor``
    exited 1 about a deployment whose boundary was working.

    Nesting is read from the environment rather than from the probe's stderr:
    the marker is a fact the daemon recorded when it built the task, while the
    text of a bwrap failure is not a contract. Two consequences, both accepted.
    A task can set the marker itself and turn a real ``FAIL`` into an
    unestablished answer — on a deployment where that FAIL is true the task
    already has the daemon's own filesystem access, so it is not the cheapest
    thing it could do, and every authoritative surface (the boot log, the
    scheduler's sweep, the admin Health pane, the heartbeat) runs in the daemon,
    where no marker exists. And a task on an *unconfined* deployment carries
    ``ISTOTA_TASK_ID`` without this marker, so the probe there is a valid one
    and the ISSUE-381 finding still reaches an operator reading a doctor run
    from inside a task.

    On a deployment whose bwrap predates ``--disable-userns`` a nested probe
    could in fact succeed, so the marker costs that shape an ``OK`` it might
    have earned. That is the safe direction, and the only one available without
    reading bwrap's stderr for a reason.

    Never raises: an unobtainable answer is ``None`` with a reason.
    """
    if _sandbox_probe_is_nested():
        return None, (
            "this process is itself inside a bubblewrap namespace "
            f"({_IN_SANDBOX_MARKER}), which is built with --disable-userns, so "
            "a probe from here cannot create a nested one and says nothing "
            "about the daemon"
        )
    try:
        from .executor import effective_sandboxing, effective_sandboxing_if_known

        # `effective_sandboxing` consults the bwrap capability probe, which
        # spawns. `probe=False` forbids that, so ask the memo instead — which is
        # usually warm in the process that matters, since the daemon probes at
        # start-up. Only a genuinely cold memo is reported as unlooked-at.
        effective = (
            effective_sandboxing(config) if probe
            else effective_sandboxing_if_known(config)
        )
    except Exception:  # noqa: BLE001 - a diagnostic must not raise
        logger.debug("sandbox availability lookup failed", exc_info=True)
        return None, "whether bubblewrap works here could not be determined"

    if effective is None:
        return None, "whether bubblewrap works here was not probed on this run"
    return effective, ""


def _sandbox_mask_availability(
    config: "Config", probe: bool,
) -> tuple[bool | None, str]:
    """Is a database mask emitted at all on this deployment, and if not, why.

    ``(True, "")`` a mask is emitted; ``(False, reason)`` none is;
    ``(None, reason)`` the run could not establish which. The third state is
    the one that earns the tuple: a check whose subject is a boundary must not
    answer "fine" when it did not look, and must not assert an exposure it did
    not observe either.

    **Two checks share it, and they read the answer in opposite directions.**
    For ``runtime.session_log_dir`` a mask is defence in depth and its absence
    is the finding; for ``runtime.task_control_dir`` a mask *over* the tree
    takes away a file every task must open, so the mask existing is the
    finding. One function either way, because a second copy of the ISSUE-381
    reasoning — ``effective_sandboxing`` rather than ``sandbox_enabled`` — is
    the ``map_basemap`` two-consumers failure waiting to happen. The reasons it
    returns are phrased about the deployment rather than about either
    directory, so both callers can quote them verbatim.

    How the answer is obtained, and the three states it comes in, are
    :func:`_deployment_sandboxing`'s: the warm-memo rule under ``probe=False``
    and the nested-probe arm are shared with the other two consumers rather
    than restated here.

    Never raises: an unobtainable answer is ``None`` with a reason, not an
    exception and not a quiet ``True``. Returning ``True`` there was the first
    draft and it reinstated ISSUE-381 in miniature — an answer nobody could get
    reported as a protection in place, with only a ``logger.debug`` behind it.
    """
    if not getattr(config.security, "sandbox_enabled", False):
        # Not "the mask covers it": there is no mask. Reported as its own reason
        # rather than skipped, because a checkout running `istota serve` runs
        # this way and the whole point of the check is to say which condition a deployment is
        # in. `runtime.bwrap` answers a different question — whether bubblewrap
        # could work here — and SKIPs on the same setting.
        return False, (
            "the sandbox is switched off on this deployment ([security] "
            "sandbox_enabled), so nothing masks anything"
        )

    effective, why = _deployment_sandboxing(config, probe)
    if effective is None:
        return None, f"{why}, so no mask can be confirmed"
    if not effective:
        return False, (
            "[security] sandbox_enabled is set but bubblewrap does not work "
            "here (see runtime.bwrap), so every task runs with the daemon's "
            "own filesystem access and nothing masks anything"
        )
    return True, ""


def _session_log_mask_shape_reason(config: "Config", log_dir: Path) -> str:
    """"" when a mask *would* cover ``log_dir``, else why it would not.

    The shape half of `_session_log_mask_finding`: a pure question about the
    configured paths, asked whether or not a mask is actually emitted. Kept
    separate so the availability arm above can report alongside it rather than
    instead of it.
    """
    try:
        from .executor import mask_protected_paths, mask_shadowed_by
    except Exception:  # pragma: no cover - defensive; executor is always importable
        return "the sandbox builder could not be consulted"

    if not config.db_path:
        return "no db_path is configured, so the sandbox masks no database directory"

    try:
        protected = mask_protected_paths(config)
        candidates: list[Path] = [Path(config.db_path).parent]
        try:
            candidates.append(config.module_db_root())
        except Exception:  # noqa: BLE001 - a misconfigured module_data_dir raises
            pass

        refused: list[Path] = []
        names: list[Path] = []
        for candidate in candidates:
            # Both names, exactly as `_mask_dir` emits them: under a symlinked
            # deployment root a mask lands at one and not the other.
            for name in (candidate, candidate.resolve()):
                if name in names:
                    continue
                names.append(name)
                if mask_shadowed_by(name, protected):
                    refused.append(name)
                    continue
                for probe in (log_dir, log_dir.resolve()):
                    if is_within(probe, name):
                        return ""
    except Exception as exc:  # noqa: BLE001 - a diagnostic must not raise
        # Not `OSError` alone. The sandbox-off shape now reaches this code,
        # which it never did while the availability arm returned early, so the
        # set of configs that get here is wider than the one it was written
        # against — and `mask_protected_paths` resolves paths from a config
        # file, where a null byte raises `ValueError` rather than `OSError`.
        return f"the mask could not be evaluated ({exc})"

    if any(
        is_within(probe, r)
        for r in refused
        for probe in (log_dir, log_dir.resolve())
    ):
        return (
            "the sandbox refuses to mask the directory above it because that "
            "directory contains the workspace or the source tree"
        )
    return "it sits outside every directory the sandbox masks"


def check_session_log_dir(config: "Config", probe: bool) -> CheckResult:
    """Where native-brain session transcripts land, and what protects them.

    The boundary is that nothing binds the directory into any sandbox; the
    database mask is defence in depth behind it, and on some shapes there is no
    mask at all — the sandbox builder refuses one over a workspace that holds the
    database, and the Docker stack never emits one where the bwrap probe fails. Which condition a
    deployment is in is not visible from a config file, so this check says it,
    and says every one that holds rather than the first.

    **It is the one check in this module that will not report ``OK`` under
    ``probe=False``**, and that is deliberate rather than an oversight. The
    module's convention for a probe it may not run is to answer from the
    filesystem and say so in the ``detail`` while still passing —
    `_binary_status` returns ``OK``, `check_subscription_usage`
    and `check_sandbox_masks` return ``SKIP``. Here the subject *is* a
    boundary, and the defect being fixed was this check reporting a protection
    that was not in place; a status an operator reads as "fine" on a run that
    did not look would be the same defect wearing a flag. It reads the warm
    probe memo first, so the divergence only bites where the answer is
    genuinely unavailable.

    The second ``WARN`` arm is about retention rather than exposure: when the
    last sweep evicted by *size*, ``retention_days`` is not the retention in
    force and the effective window is a function of load. An operator who wanted
    fourteen days and is getting three should be told, not left to infer it from
    a directory listing.

    The writer and the sweep have separate gates. A disabled or unreachable
    native brain stops new files, but active retention rules still apply to the
    files already on disk, so either half makes this check relevant.

    **The two arms are composed, not raced.** Returning at the first was the
    first draft and it made the retention arm unreachable on precisely the
    deployments that most need it: a refused mask and an operator-set ``dir``
    are both *permanent* conditions, so a check that
    returned on either could never go on to say that the ceiling was what
    actually bound. Both facts land in one result.
    """
    name = "runtime.session_log_dir"
    cfg = config.brain.native.session_log
    native_reachable = _native_is_reachable(config)
    sweep_enabled = cfg.retention_days > 0 or cfg.max_total_gb > 0
    if not native_reachable and not sweep_enabled:
        return CheckResult(
            name,
            SKIP,
            "no brain routing reaches the native harness, which is the only "
            "writer of session logs",
        )
    if not cfg.enabled and not sweep_enabled:
        return CheckResult(
            name, SKIP, "session logs are disabled ([brain.native.session_log] enabled)"
        )

    from .session.session_log import (
        SWEEP_STATE_KEY,
        SWEEP_STATE_NAMESPACE,
        decode_sweep_state,
        resolve_session_log_dir,
    )

    log_dir = resolve_session_log_dir(config.db_path, cfg.dir)

    # Writable first: an unwritable directory means no transcript is being
    # written at all, which outranks anything about who else could read one.
    if log_dir.exists():
        if not log_dir.is_dir():
            return CheckResult(
                name,
                FAIL,
                f"{log_dir} exists but is not a directory",
                remedy="Move it aside, or point [brain.native.session_log] dir elsewhere.",
            )
        if not os.access(log_dir, os.W_OK):
            return CheckResult(
                name,
                FAIL,
                f"{log_dir} is not writable",
                remedy=f"chown/chmod {log_dir} so the daemon's user can write to it.",
            )
    else:
        # Nothing creates it until the first native task, so an install that has
        # not run one is healthy. What matters is whether the parent allows it.
        parent = log_dir.parent
        if not (parent.is_dir() and os.access(parent, os.W_OK)):
            return CheckResult(
                name,
                FAIL,
                f"{log_dir} does not exist and {parent} is not writable",
                remedy=f"Create {log_dir} and make it writable by the daemon's user.",
            )

    files, total = _session_log_tree(log_dir)
    plural = "" if files == 1 else "s"
    if cfg.max_total_gb > 0 and math.isfinite(cfg.max_total_gb):
        size = f"{total / 1_073_741_824:.2f} GB of {cfg.max_total_gb:.1f} GB"
    else:
        # `isfinite` because the sweep reads a non-finite ceiling as no ceiling
        # (TOML spells `inf`), and this is the one place the two consumers of
        # the setting could disagree about what it means to an operator.
        size = f"{total / 1_073_741_824:.2f} GB, no ceiling configured"
    observed = f"{log_dir}: {files} file{plural}, {size}"

    findings: list[str] = []
    remedies: list[str] = []

    mask = _session_log_mask_finding(config, log_dir, probe)
    if mask:
        findings.append(mask)
        remedies.append(
            "Nothing binds the directory into a sandbox, which is the boundary; "
            "keep [security] sandbox_ro_paths narrow so nothing starts to."
        )

    # Retention: is the ceiling what is actually reclaiming? Only worth asking
    # while the sweep is running — with both rules off the scheduler's gate is
    # false and nothing rewrites the row, so a stale `deleted_size` from before
    # they were switched off would warn for ever, about a retention rule that no
    # longer runs at all.
    if cfg.retention_days > 0 or cfg.max_total_gb > 0:
        swept = None
        try:
            from . import db as _db

            with _db.get_db(config.db_path) as conn:
                row = _db.shared_kv_get(conn, SWEEP_STATE_NAMESPACE, SWEEP_STATE_KEY)
            swept = decode_sweep_state(row["value"]) if row else None
        except Exception:  # noqa: BLE001 - no sweep record is a normal answer
            swept = None
        if swept and swept.get("still_over"):
            # Ahead of `deleted_size` because it is the worse condition: the tree
            # is over its ceiling and everything left is inside the live window
            # or could not be removed, so nothing is reclaiming it at all.
            findings.append(
                "the last sweep left the tree over its ceiling with nothing it "
                "could evict"
            )
            remedies.append(
                "Raise [brain.native.session_log] max_total_gb; the tree is over it "
                "and the sweep has nothing left it is allowed to take."
            )
        elif swept and swept.get("deleted_size"):
            findings.append(
                f"the last sweep evicted {swept['deleted_size']} file(s) by size, so "
                f"retention_days = {cfg.retention_days} is not the retention in force"
            )
            remedies.append(
                "Raise [brain.native.session_log] max_total_gb, or lower "
                "retention_days so the configured window matches what the disk allows."
            )

    if findings:
        return CheckResult(
            name,
            WARN,
            f"{observed}; " + "; ".join(findings),
            remedy=" ".join(remedies),
        )
    return CheckResult(name, OK, observed)


# The three prefixes the control tree's mask axis renders under. The split is
# `_MASK_EXPOSED` / `_MASK_UNKNOWN` above with the direction inverted: there a
# mask is defence in depth and its absence is the finding, here a mask over the
# tree takes away a file the task must open, so the mask *existing* is.
#
# `_CONTROL_MASK_UNKNOWN` is deliberately worded so it does not contain the
# established sentence as a substring. The session-log check's own lesson was a
# fixed prefix asserting the exposure in its first clause and disclaiming it in
# the second; a prefix that reads as the assertion plus a hedge is the same
# defect, and it also makes the two states indistinguishable to anything
# grepping the detail — including this module's own tests.
_CONTROL_MASKED = "the task control directory is masked out of every sandbox"
_CONTROL_WOULD_BE_MASKED = (
    "the task control directory would be masked out of every sandbox"
)
_CONTROL_MASK_UNKNOWN = (
    "whether the database mask reaches the task control directory could not be "
    "established"
)

_CONTROL_OVERLAP_REMEDY = (
    "Nothing model-writable may be at or above the control tree: the framework "
    "writes every task's assembled prompt, briefing metadata and prepared image "
    "attachments there. Move the overlapping path, or point temp_dir somewhere "
    "no bind reaches."
)

_CONTROL_TREE_REMEDY = (
    "The daemon creates each level 0700 and re-asserts the mode on every task, "
    "so it repairs a widened mode by itself: move aside anything standing at "
    "one of these paths that is not a directory, and the next task recreates it."
)

# Separate from the one above, because the action depends on something only the
# reader knows. The check compares against its own euid and cannot tell whether
# this process is the daemon, so the remedy has to offer both readings rather
# than sending an operator to chown a tree that was already correct.
_CONTROL_TREE_UID_REMEDY = (
    "Check which account the daemon runs as. If it is the uid that owns the "
    "directory, nothing is wrong and this line is only the account you ran the "
    "check from; if it is not, chown the tree to the daemon's user, since the "
    "daemon refuses a level it does not own."
)

_CONTROL_MASK_REMEDY = (
    "Point temp_dir outside the database directory, or move db_path. The "
    "database mask is the sandbox's last mount operation, so a control "
    "directory under it cannot be opened inside the namespace and every "
    "Claude Code task fails at start-up on a file its own request named."
)


def _severer(a: str, b: str) -> str:
    """The worse of two statuses, FAIL over WARN over OK."""
    order = {OK: 0, SKIP: 0, WARN: 1, FAIL: 2}
    return a if order.get(a, 0) >= order.get(b, 0) else b


def _overlaps(a: Path, b: Path) -> bool:
    """Whether either path is at or inside the other.

    Both directions, exactly as ``config._warn_ro_paths_over_control_tree``
    compares: above the control tree reaches every user's, inside it reaches
    one user's or one task's — which is smaller and no more acceptable.

    A plain ``PurePath`` comparison, so it does **not** mirror
    ``get_task_control_dir``'s case-folded refusal of a ``user_id`` equal to
    ``CONTROL_DIR_NAME``. On a case-insensitive filesystem a name differing
    only in case reaches the same directory and this returns False. Left as
    written rather than case-folded: the comparison would then be wrong on
    every case-*sensitive* filesystem, which is where bubblewrap runs and
    therefore where a bind exists at all — which is also why the shared
    :func:`~istota.sandbox.user_scope.paths_overlap` it delegates to is lexical.

    Kept as a named local rather than replaced by that import at its call
    sites, because the case-folding caveat above is about *this* comparison
    and belongs where the reader of it looks.
    """
    return paths_overlap(a, b)


# Every path this module resolves is a config value or a join of one, and
# `Path.resolve()` answers with a different exception per failure and per
# interpreter. `RuntimeError` is in the tuple for CPython 3.11, whose pathlib
# raises it on a symlink loop rather than returning; 3.12 delegates to
# `os.path.realpath` and does not. `pyproject.toml` floors at 3.11, and this
# module's contract is that it never raises.
_PATH_ERRORS = (OSError, ValueError, TypeError, AttributeError, RuntimeError)


def _control_level_findings(path: Path, label: str) -> list[tuple[str, str, str]]:
    """One level of the control tree: a real directory, ours, at 0700.

    ``(status, finding, remedy)`` triples, empty when the level is healthy.
    Applied to the root **and to each configured user's level**, because
    ``_ensure_control_level`` asserts type, ownership and mode at all three and
    fails the task from any of them — so inspecting only the root reports a
    healthy deployment while every task of one user fails at start-up.
    ``get_task_control_dir``'s containment equality does not cover it either:
    it compares paths and says nothing about who owns one.

    A missing level is not a finding. ``ensure_task_control_dir`` creates the
    tree on the first task, so an install that has not run one is healthy, and
    a user who has never had a task has no level yet.
    ``runtime.writable_dirs.temp_dir`` is the check that says whether it will
    be creatable.

    ``lstat`` rather than ``stat``, because a symlink here is one of the two
    states ``get_task_control_dir`` refuses and following it would report the
    mode and owner of whatever it points at.

    **The ownership arm is a WARN and the type arms are FAILs**, which is not
    an inconsistency. A symlink or a regular file at a level is a fact about
    the filesystem and reads the same from any process. A uid comparison is
    not: the only uid available here is *this process's*, and doctor has four
    entry points of which ``istota doctor`` is commonly run by an operator's
    own account or by root. A FAIL there would set ``exit_code`` to 1 and, on
    the scheduler's sweep, mail every admin about a tree that is exactly
    correct — the precedent `check_subscription_usage` states for never
    failing on a fact that is not a defect in the host. So the finding reports
    both uids and lets the reader see which case they are in.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return []
    except OSError as exc:
        return [(
            WARN,
            f"{label} ({path}) could not be inspected ({exc.strerror or exc})",
            _CONTROL_TREE_REMEDY,
        )]

    if stat.S_ISLNK(st.st_mode):
        return [(
            FAIL,
            f"{label} ({path}) is a symlink rather than a directory the daemon "
            f"owns, so no task can name a control directory under it",
            _CONTROL_TREE_REMEDY,
        )]
    if not stat.S_ISDIR(st.st_mode):
        return [(
            FAIL,
            f"{label} ({path}) exists and is not a directory, so every task "
            f"under it fails at start-up",
            _CONTROL_TREE_REMEDY,
        )]

    out: list[tuple[str, str, str]] = []
    # `hasattr` because the module's contract is that it never raises and
    # `os.geteuid` does not exist on every platform — the same guard the
    # devbox identity check uses.
    euid = os.geteuid() if hasattr(os, "geteuid") else None
    if euid is not None and st.st_uid != euid:
        out.append((
            WARN,
            f"{label} ({path}) is owned by uid {st.st_uid} while this process "
            f"runs as uid {euid}: if the daemon is not uid {st.st_uid} it will "
            f"refuse a level it does not own and every task under it fails at "
            f"start-up",
            _CONTROL_TREE_UID_REMEDY,
        ))
    mode = stat.S_IMODE(st.st_mode)
    if mode != 0o700:
        out.append((
            WARN,
            f"{label} ({path}) is mode {mode:04o} rather than 0700, so another "
            f"local account can reach the control files under it",
            _CONTROL_TREE_REMEDY,
        ))
    return out


def _control_overlap_findings(
    config: "Config", users: list[str], root: Path,
) -> list[tuple[str, str, str]]:
    """Anything the model can reach at or above the control tree.

    This is the axis the whole change rests on. The tree is a *sibling* of the
    per-user workspaces rather than a child of one, which is what removes the
    symlink-swap window ISSUE-320 measured instead of racing it — and that is a
    property of the rendered config, not of the code, so it is a property the
    suite cannot see and doctor can.

    **Every bind `build_bwrap_cmd` emits whose path a config alone determines**,
    compared in both directions. Enumerating fewer was the first draft's defect
    and it was not a cosmetic one: with ``temp_dir`` set under
    ``{developer.repos_dir}/{user_id}`` the whole tree sits inside a read-write
    bind and the check reported ``ok``.

    - ``{temp_dir}/{user_id}``, the sandbox's ``--chdir`` target and
      ``ISTOTA_DEFERRED_DIR``. Checked whatever the sandbox setting says,
      because the model writes there on every shape. A user id equal to
      ``CONTROL_DIR_NAME`` lands here, since ``get_user_temp_dir`` is a plain
      join — ``get_task_control_dir`` refuses that name, and this is what says
      why out loud rather than leaving an operator with a user whose every task
      fails and nothing in the config pointing at the cause.
    - ``security.sandbox_ro_paths``, bound verbatim.
      ``config._warn_ro_paths_over_control_tree`` already warns at load; this
      repeats it because that warning goes to a log once per process and
      doctor is the surface an operator reads.
    - ``{repos_dir}/{user_id}`` and the package cache under it, read-write for
      a user who may develop.
    - ``{mount}/Users/{user_id}`` read-write and ``{mount}/Channels`` — the
      last as the whole directory, since the bind is per conversation token
      and doctor has no task to take one from.
    - the **per-resource mounts**, which are the reason this axis reports more
      than the guards themselves cover. A ``user_resources`` row resolves to
      ``mount / resource_path``, bounded by the workspace root and
      nothing else, so on a layout where ``temp_dir`` sits under the mount a
      row naming the tree binds it — read-write or read-only — and neither
      ``native_fs_roots`` entry nor the ``extra_ro_binds`` bind covers a
      sibling task's directory. ``native_fs_roots``' docstring records that as
      a known gap on the grounds that no shipped shape produces the layout and
      that refusing a resource path is a decision about resources. Reporting it
      is neither of those: it costs one comparison per row, it is silent on
      every shape that ships, and a gap named only in a docstring is one
      nothing would ever notice.

    A read-only bind is reported as readily as a read-write one. Read-only over
    the tree is the read exposure rather than the write vector — one task
    reading every other task of that user's assembled prompt — which is the
    same thing the load-time ``sandbox_ro_paths`` warning is about.

    Everything but the first is gated on the *requested* ``sandbox_enabled`` —
    the same gate ``config._warn_ro_paths_over_control_tree`` takes, and for
    the same two reasons: with the sandbox off nothing is bound at all, so
    there is no bind for an entry to widen, and the effective predicate spawns.

    Never raises: a path that cannot be resolved is skipped rather than
    reported, since a path this cannot resolve is one no bind can name either.
    """
    from .executor import (  # noqa: PLC0415 - executor pulls in most of the package
        get_user_repos_dir,
        get_user_temp_dir,
        resolve_sandbox_cache_dir,
    )
    from .sandbox.developer_scope import developer_scope  # noqa: PLC0415

    def _cache_dir(config: "Config", user_id: str) -> Path | None:
        return resolve_sandbox_cache_dir(
            config, user_id, developer=developer_scope(config, None, user_id),
        )

    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()

    def _check(label: str, path: Path | None) -> None:
        if path is None:
            return
        try:
            resolved = Path(path).resolve()
        except _PATH_ERRORS:
            return
        if not _overlaps(resolved, root):
            return
        finding = f"{label} ({resolved}) overlaps the control tree"
        if finding in seen:
            return
        seen.add(finding)
        out.append((WARN, finding, _CONTROL_OVERLAP_REMEDY))

    for user_id in users:
        try:
            _check(f"the workspace of user {user_id!r}", get_user_temp_dir(config, user_id))
        except _PATH_ERRORS:
            continue

    security = getattr(config, "security", None)
    if not getattr(security, "sandbox_enabled", False):
        return out

    for entry in getattr(security, "sandbox_ro_paths", None) or ():
        try:
            _check(f"the sandbox_ro_paths entry {entry!r}", Path(entry))
        except _PATH_ERRORS:
            continue

    for user_id in users:
        for label, resolver in (
            ("the repos subtree", get_user_repos_dir),
            ("the package cache", _cache_dir),
        ):
            try:
                _check(f"{label} of user {user_id!r}", resolver(config, user_id))
            except Exception:  # noqa: BLE001 - a diagnostic must not raise
                continue

    mount = getattr(config, "workspace_path", None)
    if not mount:
        return out
    try:
        mount = Path(mount)
    except _PATH_ERRORS:
        return out

    # The whole directory rather than one token's: the bind is per
    # conversation and doctor has no task to take a token from, so the
    # question it can answer is whether the tree is reachable from any of them.
    _check("the Channels directory on the mount", mount / "Channels")

    users_map = getattr(config, "users", None)
    for user_id in users:
        _check(f"the mounted home of user {user_id!r}", mount / "Users" / user_id)
        try:
            user_config = users_map.get(user_id)
        except AttributeError:
            continue
        for resource in getattr(user_config, "resources", None) or ():
            path = getattr(resource, "path", "")
            if not path or not isinstance(path, str):
                continue
            try:
                # `lstrip("/")` exactly as `build_bwrap_cmd` and
                # `native_fs_roots` do: an absolute `resource_path` is
                # re-rooted under the mount rather than escaping it.
                candidate = mount / path.lstrip("/")
            except _PATH_ERRORS:
                continue
            # Deliberately not gated on the path existing, unlike the two
            # binds themselves. A row naming a directory that is not there yet
            # binds it the moment it appears, and the control root is created
            # by the first task that runs.
            _check(
                f"the {getattr(resource, 'type', '?')} resource {path!r} of "
                f"user {user_id!r} ({getattr(resource, 'permissions', '?')})",
                candidate,
            )
    return out


def _control_mask_finding(
    config: "Config", root: Path, probe: bool,
) -> tuple[str, str] | None:
    """``(finding, remedy)`` when the database mask reaches the control tree.

    The mask is an empty read-only tmpfs emitted as the *last* mount operation
    and cannot be worked around, so a control directory under one could never
    be opened inside the namespace: the composed system prompt would be named
    by ``BrainRequest.composed_system_prompt_path`` and unreadable at that
    path, and both Claude Code backends would fail at start-up on a file their
    own request pointed at. ``## Design`` claims the layout avoids this on all
    three shipped shapes; this is what checks the claim against the config a
    deployment actually rendered rather than against the one it was written
    from.

    **Both directions**, through `_overlaps`, for the reason that function's
    docstring gives. A mask *above* the tree takes every user's away; a mask
    *inside* it takes one user's or one task's, which is smaller and no more
    acceptable — and it is emitted rather than refused, since
    ``{temp_dir}/.control/{user}`` shadows nothing in ``mask_protected_paths``.
    Testing only the upward direction was the first draft and it reported no
    finding on a ``db_path`` inside a user's own control subtree.

    **The shape question is asked first and the availability question only
    where its answer can change the verdict.** Availability is
    ``effective_sandboxing``, which spawns; on every layout where no mask would
    reach the tree the answer cannot matter, so asking it would pay a
    subprocess per doctor run for a fact nothing reads. That is the inverse of
    ``runtime.session_log_dir``, where the absence of a mask is itself the
    finding and availability therefore has to be asked every time.

    **A mask the builder refuses is not a mask.** ``mask_shadowed_by`` is the
    sandbox builder's own predicate rather than a copy of it, for the reason
    its docstring gives: "is the tree under ``db_path.parent``" answers True on
    a config whose ``db_path.parent`` is the workspace, where
    ``_mask_dir`` refuses outright, so a copy would report a mask that is never
    emitted.

    Being unable to consult the builder returns ``None`` rather than a finding,
    and that is the safe direction here where it would not be in the session-log
    check: there the absence of a mask is the exposure, so silence would hide
    one; here the presence of a mask is, so an unanswerable question cannot
    have found one. No ``db_path`` is the same answer for the same reason —
    there is no database directory to mask.

    A **relative** ``db_path`` is out of scope, as a relative ``temp_dir`` is
    for the caller: ``resolve()`` would answer against the calling process's
    working directory, so the same config would report a finding in the daemon
    and none in a skill CLI.
    """
    try:
        from .executor import (  # noqa: PLC0415 - executor pulls in most of the package
            mask_protected_paths,
            mask_shadowed_by,
        )
    except Exception:  # pragma: no cover - defensive; executor is always importable
        logger.debug("task control dir: the sandbox builder could not be consulted")
        return None

    db_path = getattr(config, "db_path", None)
    if not db_path:
        return None
    try:
        if not Path(db_path).is_absolute():
            return None
    except _PATH_ERRORS:
        return None

    try:
        protected = mask_protected_paths(config)
        candidates: list[Path] = [Path(db_path).parent]
        try:
            candidates.append(config.module_db_root())
        except Exception:  # noqa: BLE001 - a misconfigured module_data_dir raises
            pass

        swallowing: list[Path] = []
        seen: list[Path] = []
        for candidate in candidates:
            # Both names, exactly as `_mask_dir` emits them: under a symlinked
            # deployment root a mask lands at one and not the other.
            for name in (candidate, candidate.resolve()):
                if name in seen:
                    continue
                seen.append(name)
                if mask_shadowed_by(name, protected):
                    continue  # the builder refuses this one, so it masks nothing
                if _overlaps(root, name):
                    swallowing.append(name)
    except Exception as exc:  # noqa: BLE001 - a diagnostic must not raise
        # Not `OSError` alone: `mask_protected_paths` resolves paths from a
        # config file, where a null byte raises `ValueError`.
        return (
            f"{_CONTROL_MASK_UNKNOWN} — the mask could not be evaluated ({exc})",
            _CONTROL_MASK_REMEDY,
        )

    if not swallowing:
        return None

    available, why = _sandbox_mask_availability(config, probe)
    if available is True:
        prefix = _CONTROL_MASKED
    elif available is False:
        prefix = _CONTROL_WOULD_BE_MASKED
    else:
        prefix = _CONTROL_MASK_UNKNOWN
    where = "inside" if root != swallowing[0] and root.is_relative_to(swallowing[0]) else "at or over"
    finding = (
        f"{prefix} — {root} is {where} {swallowing[0]}, which the sandbox masks "
        f"with an empty read-only tmpfs as its last mount operation"
    )
    if why:
        finding = f"{finding}, and {why}"
    return finding, _CONTROL_MASK_REMEDY


def check_task_control_dir(config: "Config", probe: bool) -> CheckResult:
    """The daemon-owned tree holding each task's framework-authored files.

    ``{temp_dir}/.control/{user_id}/task_{id}`` holds both halves of the
    assembled prompt, the briefing metadata and the prepared image attachments.
    The model must be able to read its own — the prompt names the attachment
    paths — and must not be able to write any of them or read another task's.
    Two mechanisms enforce that (one ``--ro-bind`` of the task's own directory,
    and the directory in both ``native_fs_roots`` lists), and both of them
    depend on a layout property that lives in the rendered config rather than
    in the code: the tree is a sibling of the per-user workspaces, so nothing
    model-writable is above it.

    **Two independent questions, both answered on every run**, following
    ``runtime.session_log_dir``. Is the tree itself made of directories the
    daemon owns at 0700, and is anything the model can reach at or above it —
    including the database mask, which reaches it from the other direction by
    taking it away. Neither pre-empts the other: an operator who reads one
    reason and fixes it would otherwise be told nothing about the second and
    would still have the tree exposed.

    ``SKIP`` with no configured users, because nothing names a control
    directory until a task runs for somebody and a check with no subject must
    not report a property holding.

    ``probe=False`` spawns nothing, and on every layout that ships neither does
    ``probe=True`` — see `_control_mask_finding`.

    **The one FAIL is a fact about the filesystem, never about a uid.** A
    ``user_id`` with no resolvable control directory, and a level that is a
    symlink or not a directory, read the same from any process; a uid
    comparison reads differently depending on who ran the check, and doctor is
    also run by hand. See `_control_level_findings`.

    Never raises. It runs on the daemon's start-up path, and it deliberately
    reports rather than repairs: ``ensure_task_control_dir`` is what creates and
    re-asserts the tree, and a diagnostic that quietly chmod'd a directory
    would make the next run's answer a fact about this one.
    """
    name = "runtime.task_control_dir"

    # Normalised once rather than at each use: `config.users` reaches here
    # from a TOML file and a database overlay, and every later reader would
    # otherwise need its own guard against a value that is not a mapping.
    users_map = getattr(config, "users", None)
    try:
        users = sorted(users_map or {})
    except TypeError:
        users = []
    if not users:
        return CheckResult(
            name, SKIP,
            "no users are configured, so nothing names a task control directory",
        )

    from .executor import _DAEMON_TEMP_ROOTS, CONTROL_DIR_NAME  # noqa: PLC0415 - executor pulls in most of the package

    temp_dir = getattr(config, "temp_dir", None)
    if not temp_dir:
        return CheckResult(
            name, FAIL, "no temp_dir is configured, so no control tree can exist",
            remedy="Set temp_dir to an absolute path the daemon owns.",
        )
    try:
        absolute = Path(temp_dir).is_absolute()
    except _PATH_ERRORS as exc:
        return CheckResult(
            name, FAIL, f"the control tree under {temp_dir!r} cannot be named: {exc}",
            remedy="Set temp_dir to an absolute path the daemon can resolve.",
        )
    if not absolute:
        # Out of scope rather than guessed at, the same way
        # `config._warn_ro_paths_over_control_tree` skips it: `resolve()` would
        # answer against the calling process's cwd, which differs between the
        # daemon, the web app and a skill CLI, so the same config would report
        # one thing here and another there.
        return CheckResult(
            name, SKIP,
            f"temp_dir ({temp_dir}) is relative, so the control tree resolves "
            f"differently in each process that loads this config",
        )
    try:
        root = Path(temp_dir).resolve() / CONTROL_DIR_NAME
    except _PATH_ERRORS as exc:
        return CheckResult(
            name, FAIL, f"the control tree under {temp_dir} cannot be named: {exc}",
            remedy="Set temp_dir to an absolute path the daemon can resolve.",
        )

    findings: list[str] = []
    remedies: list[str] = []
    status = OK

    def _note(triple: tuple[str, str, str]) -> None:
        nonlocal status
        severity, finding, remedy = triple
        status = _severer(status, severity)
        findings.append(finding)
        if remedy and remedy not in remedies:
            remedies.append(remedy)

    for triple in _control_level_findings(root, "the control tree"):
        _note(triple)

    # Resolution, per user rather than for a representative one: the refusals
    # are per-user-id (an id that is not a plain component, or one equal to
    # `CONTROL_DIR_NAME`), so one user can be unable to run a task while every
    # other user is fine — and the id is the thing an operator would change.
    from .executor import get_task_control_dir  # noqa: PLC0415

    unresolvable: list[str] = []
    for user_id in users:
        try:
            resolved = get_task_control_dir(config, user_id, 0)
        except Exception:  # noqa: BLE001 - a diagnostic must not raise
            resolved = None
        if resolved is None:
            unresolvable.append(user_id)
            continue
        # The per-user level, which `_ensure_control_level` asserts over
        # exactly as it does the root. A resolvable path says nothing about
        # who owns the directory at it.
        for triple in _control_level_findings(
            resolved.parent, f"the control directory of user {user_id!r}",
        ):
            _note(triple)
    if unresolvable:
        _note((
            FAIL,
            "no control directory can be named for "
            + ", ".join(repr(u) for u in unresolvable)
            + ", so every task of those users fails at start-up",
            "Rename the user, or clear whatever is standing at "
            f"{root}; the id must be a plain path component and must not be "
            "one of the daemon's own temp roots ("
            + ", ".join(repr(n) for n in _DAEMON_TEMP_ROOTS) + ").",
        ))

    for triple in _control_overlap_findings(config, users, root):
        _note(triple)

    mask = _control_mask_finding(config, root, probe)
    if mask:
        _note((WARN, mask[0], mask[1]))

    plural = "" if len(users) == 1 else "s"
    try:
        st = os.lstat(root)
    except OSError:
        shape = "not created yet"
    else:
        # Only a directory's mode is worth printing. A symlink's is 0777 by
        # convention and would sit in the observed line contradicting the
        # finding beside it that says the root is a symlink.
        shape = (
            f"mode {stat.S_IMODE(st.st_mode):04o}"
            if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)
            else "not a directory"
        )
    observed = f"{root}: {shape}, {len(users)} configured user{plural}"

    if not findings:
        return CheckResult(name, OK, observed)
    return CheckResult(
        name,
        status,
        f"{observed}; " + "; ".join(findings),
        remedy=" ".join(remedies),
    )


# The two remedies this check can offer. Both are fixed literals: `detail` and
# `remedy` are built from these plus a percentage, a duration, a resolver branch
# name and the configured fallback brain kind — never from the credential, the
# raw response body or an exception string. The fallback kind is safe to
# interpolate because `_validate_brain_fallback` blanks anything outside
# `KNOWN_BRAIN_KINDS` at load, and it is a setting rather than a secret.
#
# There used to be three. The other two answered a failure to obtain a reading —
# check your egress, re-run `claude setup-token`, the response shape changed —
# and both went with the WARNs they accompanied. A remedy belongs on a row an
# operator can act on, and "the endpoint will not serve this credential class"
# is not one: those rows are SKIPs now, carrying the reason and no instruction.
_USAGE_BUSY_REMEDY = (
    "Tasks will fail over to the {fallback} brain when this window is exhausted."
)

# The same row on a deployment with no `[brain] fallback` configured. The literal
# above asserted a failover that most deployments do not have: `claude_code` has
# never had an implicit fallback, and since ISSUE-362 neither has any other kind,
# so an exhausted window fails the task outright. Naming a repair the operator
# can act on beats promising a reroute that will not happen.
_USAGE_BUSY_NO_FALLBACK_REMEDY = (
    "No [brain] fallback is configured, so tasks fail when this window is "
    "exhausted. Set one to reroute them."
)


def check_subscription_usage(config: "Config", probe: bool) -> CheckResult:
    """Plan utilization for the Claude Code subscription, with its reset times.

    On a subscription deployment the dashboard's cost column is deliberately
    blank — a plan-equivalent list price is not spend — so these windows are the
    only budget there is, and the deployment currently learns it is out of plan
    headroom at the moment a task fails over.

    **This check never returns FAIL, at any utilization.** ``exit_code`` returns
    1 on any FAIL and ``scheduler._alert_doctor_failures`` messages every admin
    on the transition into failure. A plan at 97% is a fact about the plan, not a
    defect in the host: it would exit non-zero on a busy but perfectly healthy
    deployment, turn the Health pane red for a condition no operator action
    resolves, and mail everyone about it. Proactive alerting on utilization is a
    reasonable thing to want and belongs in a poller with its own per-window
    threshold state, not smuggled through doctor's failure channel.

    ``subscription_usage`` is imported inside the function, not at module scope:
    ``_validate_forge_clis`` imports this module from inside every
    ``load_config``, which runs in every CLI invocation and every host-side skill
    CLI the proxy spawns per call.
    """
    name = "runtime.subscription_usage"
    settings = getattr(getattr(config, "brain", None), "claude_code", None)

    if not getattr(settings, "subscription_usage", True):
        return CheckResult(name, SKIP, "subscription usage polling is disabled")
    if not probe:
        # Before the import, and before anything is asked of the module: the
        # reading is a network request and there is no cheap filesystem answer
        # that would still be true.
        return CheckResult(
            name,
            SKIP,
            "utilization cannot be observed without a network request (probe disabled)",
        )

    from istota.usage import subscription as subscription_usage

    # One clock for the fetch, the countdowns and the staleness age. Reading the
    # wall clock twice would let a cached snapshot's age be measured against a
    # different moment than the one the module used to decide it was fresh.
    now = time.time()
    snapshot = subscription_usage.get_snapshot(config, now_ts=now)

    # Two of the module's errors are conditions rather than faults, and a WARN
    # about network egress would be nonsense for either. `DISABLED_ERROR` is
    # unreachable through the gate above and handled anyway: the module reads
    # the same setting defensively and its own answer is the authoritative one.
    if snapshot.error in (
        subscription_usage.NO_CREDENTIAL_ERROR,
        subscription_usage.DISABLED_ERROR,
    ):
        return CheckResult(name, SKIP, snapshot.error)

    if snapshot.error and not snapshot.has_data:
        # SKIP, not WARN. This used to warn, on the reading that a reading the
        # operator expected and did not get is a problem worth surfacing. On the
        # deployment shapes that actually run, it is not: the endpoint does not
        # serve the long-lived setup-token credential Ansible and Docker deploy,
        # answering it with a persistent 429, so the WARN was permanent, matched
        # no operator action, and coloured the Health pane for a host with
        # nothing wrong with it. A reading that cannot be obtained is a check
        # that does not apply here, which is what SKIP means. The reason is
        # still carried, so anyone asking why the card is absent can read it.
        return CheckResult(name, SKIP, _usage_error(snapshot))

    if not snapshot.windows:
        # Unreachable: every error-free return from `get_snapshot` carries
        # windows, and the one that does not sets NO_WINDOWS_ERROR. Guarded
        # anyway, because the alternative is an IndexError below, and
        # `run_checks` turns a raising check into exactly the FAIL this check
        # exists never to produce. Two lines make the promise structural rather
        # than inherited from another module's invariant.
        return CheckResult(name, SKIP, subscription_usage.NO_WINDOWS_ERROR)

    # A snapshot with both windows and an error is the stale-cache branch: real
    # numbers from an older fetch, plus the failure that made them old.
    stale_note = ""
    if snapshot.error:
        age = snapshot.age_seconds(now)
        stale_note = (
            f"last successful reading is {_duration(age)} old: {_usage_error(snapshot)}"
        )
        stale_after = _setting_float(
            settings, "subscription_usage_stale_after_seconds", 3600.0
        )
        if age > stale_after:
            # Same reasoning as the no-data branch above: a reading this old
            # means the fetches are failing, which on a server shape is the
            # steady state rather than a fault. The numbers are too old to
            # report as current, so there is nothing to check.
            return CheckResult(name, SKIP, stale_note)

    # Worst first, and all of them: "5-hour at 12%, weekly at 94%" and "5-hour at
    # 94%, weekly at 12%" call for different operator responses, and this one
    # line is the whole of what a terminal reader sees.
    # A window that reset after the reading was taken is listed last and never
    # judged: its percent is the old window's (ISSUE-1244).
    judged = sorted(
        (w for w in snapshot.windows if not w.reset_since_read),
        key=lambda w: w.percent,
        reverse=True,
    )
    reset = [w for w in snapshot.windows if w.reset_since_read]
    detail = "; ".join(_usage_window(w) for w in judged + reset)
    if stale_note:
        # Inside `stale_after` the status is still what the numbers say — that
        # threshold is the whole point of the setting — but the line has to
        # admit the numbers are old and say why. Otherwise an hour-long outage
        # reads as `OK` with an hour-old percentage beside a countdown that has
        # been recomputed against the current clock, which is the most
        # misleading pair this check could print. The admin card and `!usage`
        # both carry the same footer for the same reason.
        detail = f"{detail}; {stale_note}"

    warn_at = _setting_float(settings, "subscription_usage_warn_percent", 80.0)
    high_at = _setting_float(settings, "subscription_usage_high_percent", 95.0)
    # The status table's two busy rows differ only in which threshold caught the
    # reading; both are WARN with the same detail and the same remedy, because
    # `high` is what turns the dashboard tile red and doctor has no third colour.
    # `min` reproduces both rows including an inverted pair, which the loader
    # corrects but which a config reaching the dataclass some other way would not.
    if judged and judged[0].percent >= min(warn_at, high_at):
        from .brain._fallback import effective_fallback_kind

        fallback_kind = effective_fallback_kind(config.brain)
        remedy = (
            _USAGE_BUSY_REMEDY.format(fallback=fallback_kind)
            if fallback_kind is not None
            else _USAGE_BUSY_NO_FALLBACK_REMEDY
        )
        return CheckResult(name, WARN, detail, remedy=remedy)
    return CheckResult(name, OK, detail)


def _usage_error(snapshot: "UsageSnapshot") -> str:
    """The module's error, plus which credential produced it.

    Which one it was is the whole diagnostic: a setup token in the environment
    and an interactive login in the keychain are refused for different reasons
    and have different repairs. The branch *name* only — the snapshot has never
    carried the credential itself.
    """
    if not snapshot.token_source:
        return snapshot.error
    return f"{snapshot.error} (credential source: {snapshot.token_source})"


def _usage_window(window: "UsageWindow") -> str:
    if window.reset_since_read:
        return f"{window.label} reset, not read since"
    text = f"{window.label} at {window.percent:g}%"
    if window.resets_in_seconds is None:
        # No reset scheduled, or an unparseable one. A terminal line is better
        # short than padded with a clause that says nothing.
        return text
    if window.resets_in_seconds <= 0:
        return f"{text} (resetting now)"
    return f"{text} (resets in {_duration(window.resets_in_seconds)})"


def _duration(seconds: float) -> str:
    """A coarse human duration: ``6d 2h``, ``1h 04m``, ``12m``, ``45s``.

    Two units at most. An operator reading "resets in 1h 04m" is deciding
    whether to wait; seconds of precision six hours out is noise.
    """
    total = int(max(0.0, seconds))
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m"
    return f"{secs}s"


def _setting_float(settings: object, field: str, default: float) -> float:
    """A numeric setting, or `default` for anything that is not a real number.

    The loader validates and corrects these fields; this is the second line, so
    that a value arriving past the loader cannot make the comparison below raise
    or silently never fire. ``bool`` is excluded explicitly — it is an ``int``,
    and ``True`` would read as a 1% threshold.
    """
    value = getattr(settings, field, None)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    as_float = float(value)
    return as_float if math.isfinite(as_float) else default


#: The last hour's task outcomes. Lifted verbatim off the two hand-rolled
#: health probes this check replaces, so the answer does not change with the
#: source of truth.
_RECENT_TASK_OUTCOMES_SQL = """
    SELECT SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END),
           SUM(CASE WHEN status = 'failed'    THEN 1 ELSE 0 END)
    FROM tasks
    WHERE created_at > datetime('now', '-1 hour')
"""


def check_task_failure_rate(config: "Config", probe: bool) -> CheckResult:
    """Are the last hour's tasks mostly failing?

    The query and the ``failed > 0 and failed >= completed`` predicate both come
    verbatim off ``heartbeat._check_self`` and the old ``!check`` command, which ran
    the same SQL and compared it the same way.

    ``WARN``, never ``FAIL``, on the rate itself: a failure rate is a symptom,
    and a check that failed the daemon's start-up report because one task failed
    an hour ago is noise on a path an operator has to be able to trust. ``FAIL``
    is for the database not answering the question at all — which is also the
    "does the schema exist" half of the old probe, and a gap
    :func:`check_framework_db` leaves open: ``PRAGMA quick_check`` never reads
    ``tasks``, so a database with no schema passes it and a missing table
    surfaces here.
    """
    import sqlite3

    name = "runtime.task_failure_rate"
    db_path = Path(config.db_path)
    if not db_path.exists():
        # `check_framework_db` already reports the absence and owns its remedy.
        return CheckResult(name, SKIP, f"{db_path} does not exist")
    try:
        # Reads without writing; see `sqlite_util.connect_read_only` for why
        # that is a `mode=rw` open with `PRAGMA query_only` on it (ISSUE-458).
        conn = sqlite_util.connect_read_only(db_path)
    except sqlite3.Error as exc:
        return CheckResult(
            name,
            FAIL,
            f"{db_path} could not be opened: {exc}",
            remedy="Restore the database from a snapshot (`python -m istota.maintenance.db_restore`).",
        )
    try:
        row = conn.execute(_RECENT_TASK_OUTCOMES_SQL).fetchone()
    except sqlite3.OperationalError as exc:
        # A missing or renamed table, which is the half `check_framework_db`
        # cannot see: `quick_check` never reads `tasks`.
        return CheckResult(
            name,
            FAIL,
            f"{db_path}: the tasks table could not be queried: {exc}",
            remedy="Run `istota init` to create or migrate the framework schema.",
        )
    except sqlite3.Error as exc:
        # Corruption, not a schema gap. `connect` under the URI form opens
        # lazily, so a file that is not a database — or a torn restore —
        # surfaces here rather than above, and `istota init` is the wrong
        # advice for it.
        return CheckResult(
            name,
            FAIL,
            f"{db_path} could not be read: {exc}",
            remedy="Restore the database from a snapshot (`python -m istota.maintenance.db_restore`).",
        )
    finally:
        conn.close()

    # `SUM` over an empty window is NULL, not 0, and an idle deployment is the
    # common case rather than a corner. Both copies coalesce before comparing.
    completed = (row[0] if row else 0) or 0
    failed = (row[1] if row else 0) or 0
    detail = f"last hour: {completed} completed, {failed} failed"
    if failed > 0 and failed >= completed:
        return CheckResult(
            name,
            WARN,
            detail,
            remedy="Inspect the failures: `istota list --status failed`.",
        )
    return CheckResult(name, OK, detail)


#: What the live probe asks the model to echo back through its Bash tool. The
#: same marker both hand-rolled probes used.
_MODEL_PROBE_MARKER = "healthcheck-ok"


def _read_user_resources(config: "Config", user_id: str) -> list:
    """The user's resource rows, for the probe's sandbox plan. Never raises.

    Through :func:`~istota.lib.sqlite_util.connect_read_only` rather than through
    ``db.get_db``, which connects read-write and *commits* on exit. That is
    :func:`check_framework_db`'s rule, and a check reached from the same CLI
    does not get an exemption from it for being a port of daemon-side code.
    What the rule is about is the commit and the create, not the ``-wal`` /
    ``-shm`` sidecars this docstring used to blame it for: a read-write open is
    the one that *removes* those on last close (ISSUE-458).

    Unlike the four other read-only sites here it does **not** check
    ``db_path.exists()`` first, and does not need to — ``connect_read_only``
    opens ``mode=rw``, which raises on a missing file rather than creating one,
    and the bare ``except`` below turns that into the empty list.

    An empty list on any failure only narrows the mounts the probe's namespace
    gets; a check about the model must not fail on the resource table.
    """
    import sqlite3

    from . import db

    try:
        conn = sqlite_util.connect_read_only(config.db_path)
    except Exception:  # noqa: BLE001 - deliberate: doctor never raises
        return []
    try:
        conn.row_factory = sqlite3.Row
        return db.get_user_resources(conn, user_id)
    except Exception:  # noqa: BLE001 - deliberate: doctor never raises
        return []
    finally:
        conn.close()


def _probe_user(config: "Config") -> str:
    """The user a deployment-level probe runs as, or ``""`` for none.

    An admin who is also a configured user, else the first configured user,
    else a sole admin. Alphabetically first at each step rather than
    insertion-ordered, so the answer does not depend on how the config happened
    to be assembled.

    **An admin id is not necessarily a user.** ``admin_users`` is read from
    ``/etc/istota/admins`` by ``load_admin_users`` and has no relationship to
    ``config.users``, so an admin with no ``UserConfig`` behind it gets a
    namespace built around a workspace that does not exist — a failure about
    the deployment's user list wearing a model-failure label. That is why the
    intersection is preferred over either list, and why "several admins" does
    not fall straight through to an arbitrary user: it takes an admin from
    among the configured ones first, so the probe runs in the sandbox shape the
    operator asked about. An empty ``admin_users`` names nobody in particular
    (:meth:`Config.is_admin` reads it as everyone on one user and nobody on
    several), which is why it falls through rather than picking.

    Deliberately not :attr:`Config.local_user_id`, which puts ``users`` ahead of
    ``admin_users`` because it answers a different question — the sole user
    under ``[web] auth = "none"``, where there is one by construction.

    A narrowing from the two probes this replaces, which ran as the invoking
    user and as the heartbeat check's owner respectively. Deliberate, and not a
    knob to restore: a health probe answers a question about the deployment, and
    neither caller's behaviour depended on which user the echo ran as — both
    only read whether the marker came back.
    """
    admins = set(getattr(config, "admin_users", None) or ())
    users = sorted(getattr(config, "users", None) or ())
    configured_admins = [user_id for user_id in users if user_id in admins]
    if configured_admins:
        return configured_admins[0]
    if users:
        return users[0]
    sole_admin = sorted(admins)
    return sole_admin[0] if len(sole_admin) == 1 else ""


def check_model_execution(config: "Config", probe: bool) -> CheckResult:
    """The model answers: ``claude -p`` echoes a marker back through Bash.

    The one member of :data:`LIVE_CHECKS`. It reaches a model and therefore
    costs money, so no caller gets it without naming the axis. It honours
    ``probe`` as well: ``probe=False`` ``SKIP``s whatever ``live`` says, because
    the no-spawn rule at the top of this module is unconditional and this is the
    most expensive possible way to break it.

    It runs the way a task's CLI runs (cli-brain-tools-only-path, Stage 1):
    through ``ClaudeCodeBrain`` on the tool harness, granting ``Bash`` alone.
    The CLI runs unwrapped with ``build_harness_cli_env``'s env, which is
    ``build_model_cli_env``'s; the ``Bash`` call runs in a tool server, under a
    NATIVE wrap of ``{temp_dir}/{user_id}`` where the sandbox is effective, so
    the probe passes only when the model, the CLI, the harness and the tool
    server all work. OK needs the marker in the answer *and* a Bash call that
    echoed it in the trace, which is what keeps "through Bash" true.

    The wrap is gated on :func:`executor.effective_sandboxing` rather than on
    ``security.sandbox_enabled``: on a shape where the flag is true and no
    namespace can be created, a wrap fails for a reason having nothing to do
    with the model. It ``SKIP``s on a brain that runs no CLI, on
    :func:`check_model_cli`'s own predicate.

    **It creates nothing under ``temp_dir``.** Doctor is a diagnostic and its
    entry points include an operator shell, so a ``sudo istota doctor`` would
    leave root-owned directories that every later task for the user then
    cannot use. The per-user temp dir must already exist, and the harness root
    is a private temporary directory removed on the way out, not
    ``{temp_dir}/.harness``.

    The FAIL detail quotes a bounded excerpt of the brain's answer, which on a
    failed run is the CLI's own error text. The redaction pass behind
    :func:`config_secrets` scrubs values it can find in the loaded ``Config``,
    and the credential the CLI carries comes from config too; the excerpt is
    safe because the CLI does not print its own credential, not because
    anything here checks. If that stops being true, classify the failure
    instead of quoting it.
    """
    name = "runtime.model_execution"
    if not probe:
        return CheckResult(
            name, SKIP, "probing is disabled; the model was not invoked"
        )
    kind = getattr(config.brain, "kind", "claude_code")
    if kind not in _CLI_BRAIN_KINDS:
        return CheckResult(
            name,
            SKIP,
            f"brain.kind = {kind!r} runs the agent loop in-process (native); no CLI to exercise",
        )
    user_id = _probe_user(config)
    if not user_id:
        return CheckResult(
            name, SKIP, "no user to run a probe as (no single admin, no configured user)"
        )

    import tempfile

    from . import db
    from .brain import BrainRequest, make_brain
    from .executor import (
        SandboxProfile,
        build_bwrap_cmd,
        build_daemon_harness,
        build_model_cli_env,
        effective_sandboxing,
    )
    from .sandbox.developer_scope import developer_scope

    remedy = "Check the model credential and network egress, then retry."
    wrap = None
    work_dir: Path | None = None
    # Where the CLI-spawned tool server reads its hello and gate, bound
    # read-only (#862). Inside the private scratch directory below rather than
    # `make_daemon_control_dir`'s `{temp_dir}/.control`, which a `sudo istota
    # doctor` would leave root-owned. Set before `wrap` is first called.
    control_dir: Path | None = None
    try:
        if effective_sandboxing(config):
            user_temp = Path(config.temp_dir) / user_id
            if not user_temp.is_dir():
                return CheckResult(
                    name,
                    SKIP,
                    f"the sandbox wrap needs {user_temp}, which the daemon has not created yet",
                )
            fake_task = db.Task(
                id=0,
                status="running",
                source_type="cli",
                user_id=user_id,
                prompt="healthcheck",
                conversation_token="",
            )
            user_resources = _read_user_resources(config, user_id)
            developer = developer_scope(config, None, user_id)

            def wrap(cmd: list[str]) -> list[str]:
                return build_bwrap_cmd(
                    cmd, config, fake_task, developer, user_resources, user_temp,
                    extra_ro_binds=[control_dir] if control_dir is not None else [],
                    profile=SandboxProfile.NATIVE,
                )

            work_dir = user_temp
        with tempfile.TemporaryDirectory(prefix="istota-doctor-") as scratch:
            scratch_dir = Path(scratch)
            if work_dir is None:
                work_dir = scratch_dir / "work"
                work_dir.mkdir()
            harness_root = scratch_dir / "harness"
            harness_root.mkdir()
            if wrap is not None:
                control_dir = (scratch_dir / "control").resolve()
                control_dir.mkdir(mode=0o700)
            brain = make_brain(config.brain)
            req = BrainRequest(
                prompt=f"Run: echo {_MODEL_PROBE_MARKER}",
                allowed_tools=["Bash"],
                cwd=work_dir,
                env=build_model_cli_env(config),
                timeout_seconds=MODEL_PROBE_TIMEOUT,
                tool_server_wrap=wrap,
                harness=build_daemon_harness(
                    config, user_id, brain_kind=getattr(brain, "kind", kind),
                    timeout_seconds=MODEL_PROBE_TIMEOUT, harness_root=harness_root,
                    control_dir=control_dir,
                ),
                # The bind's projection where there is one. Unwrapped, roots
                # alone would read to the harness as a sandboxed shape with
                # its wrap missing, and it refuses that.
                fs_read_roots=[work_dir] if wrap is not None else None,
                fs_write_roots=[work_dir] if wrap is not None else None,
                streaming=False,
            )
            result = brain.execute(req)
    except Exception as exc:  # noqa: BLE001 - deliberate: doctor never raises
        return CheckResult(
            name,
            FAIL,
            f"`claude -p` could not be run (as {user_id}): {type(exc).__name__}: {exc}",
            remedy=remedy,
        )

    answered = _MODEL_PROBE_MARKER in (result.result_text or "")
    if answered and _bash_echoed_marker(result.execution_trace):
        return CheckResult(
            name, OK, f"`claude -p` echoed {_MODEL_PROBE_MARKER!r} through Bash (as {user_id})"
        )
    if result.stop_reason == "timeout":
        return CheckResult(
            name,
            FAIL,
            f"`claude -p` timed out after {MODEL_PROBE_TIMEOUT}s (as {user_id})",
            remedy=remedy,
        )
    observed = _probe_output_line(result.result_text) or "(no output)"
    if answered:
        return CheckResult(
            name,
            FAIL,
            f"`claude -p` answered {_MODEL_PROBE_MARKER!r} without running it "
            f"through Bash (as {user_id}): {observed}",
            remedy="Check that the tool harness starts its tool server, then retry.",
        )
    return CheckResult(
        name,
        FAIL,
        f"`claude -p` stopped ({result.stop_reason}) without {_MODEL_PROBE_MARKER!r} "
        f"(as {user_id}): {observed}",
        remedy=remedy,
    )


def _bash_echoed_marker(trace_json: str | None) -> bool:
    """Whether the trace holds a Bash call whose command names the marker."""
    try:
        entries = json.loads(trace_json or "[]")
    except (TypeError, ValueError):
        return False
    if not isinstance(entries, list):
        return False
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("type") != "tool":
            continue
        if _MODEL_PROBE_MARKER in str(entry.get("raw") or ""):
            return True
    return False


def _probe_output_line(text: str | None, limit: int = 160) -> str:
    """One capped line, for a subprocess stream quoted into a ``detail``."""
    return " ".join((text or "").split())[:limit]


# ---------------------------------------------------------------------------
# security.*
# ---------------------------------------------------------------------------


#: Names that only an environment istota itself built for something other than
#: the daemon carries. Istota's task env builders set them
#: (`task_env.build_task_runtime`, and the scheduler's skill-task env sets the
#: id) and nothing else on a deployment does, so finding one is evidence that
#: ``os.environ`` here is not the daemon's.
#:
#: * ``ISTOTA_TASK_ID`` is on every task env and is not in
#:   ``_EXECUTOR_PROXY_ONLY_VARS``, so it survives into both the model's own
#:   environment and ``proxy_base_env``, which is what a host-side skill CLI
#:   runs with. A cron ``command`` job and a heartbeat ``shell-command`` carry
#:   it too (a check's id is negative). The general marker.
#: * ``ISTOTA_SANDBOXED`` is narrower (it needs the sandbox in effect and the
#:   proxy on), and kept so the answer does not depend on one name.
#:
#: ``PRECOMMIT_SCANS_REQUIRED`` is deliberately not one. Those two shells carry
#: it, but they carry ``ISTOTA_TASK_ID`` as well, and an operator may set it on
#: the daemon (ISSUE-291 made it an override), where it would turn a real FAIL
#: into a SKIP.
#:
#: Named markers rather than the ``ISTOTA_`` namespace: the daemon's own
#: environment carries ``ISTOTA_CONFIG_PATH`` and ``ISTOTA_ADMINS_FILE``, so a
#: namespace test would skip everywhere and the check would never fail at all.
_NON_DAEMON_ENV_MARKERS = ("ISTOTA_TASK_ID", "ISTOTA_SANDBOXED")


def _non_daemon_env_markers() -> list[str]:
    """Which of :data:`_NON_DAEMON_ENV_MARKERS` this process carries."""
    return [n for n in _NON_DAEMON_ENV_MARKERS if os.environ.get(n)]


def check_skill_model_credential(
    config: "Config", probe: bool
) -> list[CheckResult]:
    """Whether a skill CLI that calls a model can authenticate (ISSUE-409).

    The fact this states was unstated anywhere, which is why the failure it
    covers could only be found by running a review. `code_review` spawns
    `claude -p` per reviewer from inside a skill CLI, and the skill proxy
    strips the Claude credential out of the environment every host-side CLI
    runs with, so for a while every review on a subscription deployment came
    back `skipped / review_failed` while the daemon's own brain worked
    perfectly. Nothing in the deployment said so.

    Two results, because they fail independently and an operator fixes them
    differently.

    ``security.skill_model_credential.wiring`` is the drift guard, and it is
    the one that catches a *re*-regression. `SKILL_MODEL_CALLERS` is a list of
    skill *names*, matched against the loaded index at task-build time, so a
    renamed or removed skill directory silently stops the injection — there is
    no import to break and no test on a deployment to go red. A name that no
    longer resolves is reported here rather than discovered by a review.

    ``security.skill_model_credential.value`` asks whether the daemon holds
    anything to inject. Only the presence of a name is ever read or reported;
    a credential's value never reaches a `CheckResult`, which is rendered into
    the admin dashboard and the boot log.

    That half reads ``os.environ``, and the process it reads is not always the
    daemon. Four of the six entry points are, and a fifth is the web unit, but
    `istota doctor` is also a command a *task* can run, and a task environment
    is the one ISSUE-390 deliberately strips the Claude credential out of. The
    two API-key names reach a task env by no route at all, so on that shape all
    three names are absent whatever the daemon holds, and the first version of
    this check answered FAIL, and exited 1, about a deployment whose reviews
    were working. So absence is only a verdict where the environment could have
    held one: `_non_daemon_env_markers` names the environments istota built for
    something other than the daemon, and the answer there is a skip.

    Presence stays OK wherever it is read, which is the asymmetry that makes
    the skip narrow rather than a hole: a credential seen answers the question
    whoever's environment it was seen in, and only absence is the unanswerable
    direction. No task env carries the CLI's credential any more
    (cli-brain-tools part 2, Stage 5), so inside a task this check now reaches
    the skip, never the OK arm; the logic does not depend on either.

    Spawns nothing, so it is safe under ``probe=False``, and never raises.
    """
    prefix = "security.skill_model_credential"
    results: list[CheckResult] = []

    try:
        from .executor import (  # noqa: PLC0415
            SKILL_DAEMON_CREDENTIAL_VARS,
            SKILL_MODEL_CALLERS,
        )
        from .llm.providers import (  # noqa: PLC0415
            model_caller_env,
            model_caller_provider,
            process_cli_auth,
        )
        from .skills._loader import (  # noqa: PLC0415
            effective_disabled_skills,
            load_skill_index,
        )
        index = load_skill_index(
            config.skills_dir, bundled_dir=config.bundled_skills_dir
        )
    except Exception as exc:  # noqa: BLE001 - a check never raises
        return [
            CheckResult(
                f"{prefix}.wiring",
                SKIP,
                f"the skill index could not be loaded: {exc}",
            )
        ]

    # The operator's own disabled set, not a user's: this is a deployment-scope
    # statement, and `effective_disabled_skills` takes a user id because a user
    # may disable a skill for themselves. "" is the deployment's own view —
    # `config.disabled_skills` plus the capability gate — so a skill one user
    # turned off, or holds no permission for, is still reported as wired.
    try:
        disabled = effective_disabled_skills(config, "", index, include_permissions=False)
    except Exception:  # noqa: BLE001 - a check never raises
        disabled = set()

    missing = sorted(n for n in SKILL_MODEL_CALLERS if n not in index)
    # Keyed by skill name the same way, so the same drift stops them silently.
    missing_daemon = sorted(n for n in SKILL_DAEMON_CREDENTIAL_VARS if n not in index)
    turned_off = sorted(n for n in SKILL_MODEL_CALLERS if n in disabled)
    live = sorted(
        n for n in SKILL_MODEL_CALLERS if n in index and n not in disabled
    )

    if missing or missing_daemon:
        named = []
        if missing:
            named.append(f"SKILL_MODEL_CALLERS names {', '.join(missing)}")
        if missing_daemon:
            named.append(
                f"SKILL_DAEMON_CREDENTIAL_VARS names {', '.join(missing_daemon)}"
            )
        results.append(
            CheckResult(
                f"{prefix}.wiring",
                FAIL,
                f"{'; '.join(named)}, which the skill index does not have — "
                f"the proxy injects no credential for a name that does not "
                f"resolve, so that skill's calls fail unauthenticated",
                remedy=(
                    "A skill was renamed or removed without updating "
                    "SKILL_MODEL_CALLERS or SKILL_DAEMON_CREDENTIAL_VARS in "
                    "executor.py."
                ),
            )
        )
    elif not live:
        results.append(
            CheckResult(
                f"{prefix}.wiring",
                SKIP,
                f"every model-calling skill is disabled on this deployment "
                f"({', '.join(turned_off) or 'none configured'})",
            )
        )
    else:
        results.append(
            CheckResult(
                f"{prefix}.wiring",
                OK,
                f"the proxy injects a model credential for {', '.join(live)}",
            )
        )

    if not live:
        return results

    # code_review runs on the configured brain, so the CLI credential
    # authenticates it only on claude_code. On native the brain's
    # own provider key does, which `brain.native` checks.
    brain_kind = getattr(getattr(config, "brain", None), "kind", "claude_code")
    if brain_kind != "claude_code":
        results.append(
            CheckResult(
                f"{prefix}.value",
                SKIP,
                f"{', '.join(live)} runs on the {brain_kind} brain, which "
                f"authenticates with its own provider's key",
            )
        )
        return results

    # What the proxy would inject: `model_caller_env`'s copy for this
    # process's auth mode, names only. Under "subscription" the credential is
    # the token, under "api_key" the `anthropic` provider's key.
    try:
        mode = process_cli_auth(config)
        provider_id, cli_reviewer = model_caller_provider(config)
        copy = model_caller_env(config, mode, provider_id, cli_reviewer=cli_reviewer)
    except Exception:  # noqa: BLE001 - a check never raises
        mode, copy = None, {}
    present = sorted(name for name in copy if name != "ISTOTA_CLI_AUTH")
    if present:
        results.append(
            CheckResult(
                f"{prefix}.value",
                OK,
                f"the proxy injects {', '.join(present)} ({mode})",
            )
        )
    elif not getattr(config.security, "skill_proxy_enabled", True):
        # With the proxy off there is no injection and no strip: the CLI is
        # re-exec'd with the daemon's own inherited environment, so whatever
        # authenticates the daemon authenticates it. Nothing to assert here,
        # and asserting anyway would report a deployment shape as broken for a
        # boundary it does not have.
        results.append(
            CheckResult(
                f"{prefix}.value",
                SKIP,
                "[security] skill_proxy_enabled = false, so a skill CLI "
                "inherits the daemon's environment directly",
            )
        )
    elif markers := _non_daemon_env_markers():
        # Absence in an environment that was never going to hold one is not a
        # verdict about the daemon. Ordered after the OK arm on purpose:
        # presence answers the question wherever it is read, so only absence is
        # unanswerable here. See the docstring.
        results.append(
            CheckResult(
                f"{prefix}.value",
                SKIP,
                f"this process carries {', '.join(markers)}, so its "
                f"environment is not the daemon's and the credential it would "
                f"inject is not visible from here",
                remedy=(
                    "Run the check in the daemon's environment (on the VM, "
                    "`istota doctor`, which runs it in the daemon container as "
                    "uid 10001), or read it from the admin dashboard's Health "
                    "pane."
                ),
            )
        )
    else:
        results.append(
            CheckResult(
                f"{prefix}.value",
                FAIL,
                f"no Claude Code credential for auth mode {mode or 'none'}, so "
                f"{', '.join(live)} will fail unauthenticated",
                remedy=(
                    'Set [brain.claude_code] auth: "subscription" with the token in '
                    'the claude_code_oauth_token secret file, or "api_key" with the '
                    "key in istota_provider_anthropic_api_key."
                ),
            )
        )
    return results


def check_secret_key(config: "Config", probe: bool) -> CheckResult:
    """Whether the encrypted secrets store has a master key to work with.

    ``secrets_store`` derives one Fernet key from ``$ISTOTA_SECRET_KEY`` and
    raises on every encrypt and decrypt without it, so a deployment missing it
    can store no credential and read none back: `istota secret`, the per-user
    ntfy service, Garmin, Monarch and the Google Workspace tokens all fail.

    Nothing said so. The failure is silent in the direction that reads as
    normal — ``_native_key_holders`` calls ``secret_key_available()`` and
    reports *0 holders* rather than an error, so "credentials cannot work
    here" rendered as "nobody has configured a credential". A setup wizard once
    generated no key at all for seven weeks and no surface anywhere reported it.

    The floor and the presence test are the secrets store's own. A second copy
    of ``_MIN_KEY_LEN`` here is precisely the drift this check exists to catch,
    so it is imported rather than restated.

    Ordering follows ``check_skill_model_credential``'s rule, and for the same
    reason: presence answers the question wherever it is read, so the OK arm
    and the too-short arm both come *before* the non-daemon skip and only
    absence is the unanswerable direction. Absence inside a task is guaranteed
    rather than informative — ``build_clean_env`` strips this name from every
    task env by design and ``_PROXY_LOOKUP_BLOCKED`` stops the proxy handing it
    back — so reading it there as the daemon's answer would fail a working
    deployment.

    **There is a fourth arm between those two, and it is the one the marker
    list cannot reach.** Under ``istota serve`` the key can live in
    ``istota.env``, and ``cmd_serve`` is the only thing in the tree that sources
    it — so ``istota doctor`` in an operator's shell is a process that carries neither
    marker *and* has never read the file, and taking its own environment as
    the answer meant a FAIL and an exit 1 about an install whose key was
    exactly where it belonged, with a remedy telling the operator to add a line
    already in the file. So an absent variable falls back to reading the
    sibling env file the daemon does source, and only a key missing from both
    is absence. The length is all that is ever read out of that file.

    **And absence itself is two verdicts rather than one**, because empty is a
    posture on one shape and the defect on the others. ``istota_secret_key``
    defaults to ``""``, ``secrets.env.j2`` renders the line only when it is
    non-empty, and the defaults file documents empty as *disabling* the store —
    so a hand-written Ansible inventory can be deliberately keyless, and a FAIL
    there pages an operator at every boot, every scheduler interval
    and the self-check heartbeat for a decision they made. ``verdict`` already
    draws that line: a warning that pages someone is a failure wearing the
    wrong label. So the ``secrets`` table settles it — rows present is the
    original defect and stays FAIL, an observed empty table is WARN, and a
    table that could not be read stays FAIL because it has established nothing.
    Only the count is read; no row is decrypted and no ciphertext is selected.

    A present key past the floor that is not 64 hex characters WARNs: the floor
    stops ``changeme``, not a passphrase, and the salt is fixed. An absent key
    on an install whose backups run adds that the snapshots leave unencrypted.

    Spawns nothing, so it is safe under ``probe=False``. Never reports the
    value or any prefix of it: a ``CheckResult`` is rendered into the boot log
    and the admin dashboard.
    """
    from istota.credentials import store as secrets_store  # noqa: PLC0415

    name = "security.secret_key"
    var = "ISTOTA_SECRET_KEY"
    floor = secrets_store._MIN_KEY_LEN
    raw = os.environ.get(var, "").strip()

    if secrets_store.secret_key_available():
        if not _DOCUMENTED_KEY_FORM.fullmatch(raw):
            return _undocumented_key_form(name, var, len(raw), "")
        return CheckResult(
            name, OK, f"{var} is set in the documented 64-hex form",
        )

    if raw:
        return CheckResult(
            name,
            FAIL,
            f"{var} is {len(raw)} characters; the floor is {floor}, so every "
            f"encrypt and decrypt of a stored credential raises",
            remedy=_secret_key_remedy(config),
        )

    # Not in this process's environment — which under `istota serve` says
    # nothing, because only `cmd_serve` sources `istota.env` and `istota
    # doctor` is a separate process that does not. Reading absence as the
    # answer there reported FAIL, and exited 1, about an install whose key was
    # sitting in the file the daemon reads at start-up: the same mistake
    # `check_skill_model_credential` records making, in a shape its marker list
    # cannot see, since an operator's shell carries neither.
    env_file, file_key = _secret_key_from_env_file(config, var)
    if file_key:
        if len(file_key) >= floor:
            if not _DOCUMENTED_KEY_FORM.fullmatch(file_key):
                return _undocumented_key_form(
                    name, var, len(file_key), f" in {env_file}, which the daemon sources at start-up,",
                )
            return CheckResult(
                name,
                OK,
                f"{var} is not in this process's environment, but a usable one "
                f"is set in {env_file}, which the daemon sources at start-up",
            )
        return CheckResult(
            name,
            FAIL,
            f"{var} in {env_file} is {len(file_key)} characters; the floor is "
            f"{floor}, so every encrypt and decrypt of a stored credential "
            f"raises",
            remedy=_secret_key_remedy(config),
        )

    if markers := _non_daemon_env_markers():
        return CheckResult(
            name,
            SKIP,
            f"this process carries {', '.join(markers)}, so its environment is "
            f"not the daemon's — {var} is stripped from a task env by design "
            f"and its absence here says nothing about the deployment",
            remedy=(
                "Run the check in the daemon's environment (on the VM, "
                "`istota doctor`, which runs it in the daemon container as "
                "uid 10001), or read it from the admin dashboard's Health "
                "pane."
            ),
        )

    # Absent, and what that costs is not one answer. `istota_secret_key`
    # defaults to `""` and `secrets.env.j2` renders the line only when it is
    # non-empty, with the defaults file documenting empty as *disabling* the
    # store — so a bare-metal deployment can legitimately run without one, and
    # paging that operator at every boot and every scheduler sweep is a warning
    # wearing a failure's label (`verdict`'s own docstring draws that line).
    # The same absence on a deployment that has stored something is the defect
    # this check was written for.
    #
    # The `secrets` table is the discriminator, and the split is deliberately
    # asymmetric: only an *observed* empty table softens the verdict. A table
    # that could not be read has not established that nothing is stored, so it
    # keeps the FAIL.
    stored = _stored_secret_count(config)
    backups = _unencrypted_backups_clause(config)
    if stored == 0:
        return CheckResult(
            name,
            WARN,
            f"{var} is not set and the secrets table is empty, so the "
            f"encrypted store is off — nothing is unreachable yet, but every "
            f"attempt to store a credential will raise{backups}",
            remedy=_secret_key_remedy(config),
        )
    counted = (
        f"{stored} stored credential{'s' if stored != 1 else ''} "
        if stored > 0
        else "any stored credential "
    )
    return CheckResult(
        name,
        FAIL,
        f"{var} is not set, so {counted}can be neither encrypted nor read "
        f"back — the secrets table is unreachable and a connected service "
        f"reports as unconfigured rather than as broken{backups}",
        remedy=_secret_key_remedy(config),
    )


#: The form `istota setup` and the stack's entrypoint generate
#: (`secrets.token_hex(32)`), and the one `credentials/store.py` documents.
_DOCUMENTED_KEY_FORM = re.compile(r"[0-9a-fA-F]{64}")


def _undocumented_key_form(name: str, var: str, length: int, where: str) -> CheckResult:
    """A master key past the length floor that is not 64 hex characters.

    The store stretches whatever it is given with scrypt under a fixed salt, so
    a passphrase holds only the entropy its words carry, where the generated
    form holds 256 bits. Only the length is reported.
    """
    return CheckResult(
        name,
        WARN,
        f"{var}{where} is {length} characters and not in the documented form "
        f"of 64 hex characters, so its strength is whatever the value carries "
        f"rather than the 256 bits of a generated key",
        remedy=(
            "Leave it in place on an install that has stored credentials: "
            "everything sealed under it becomes unreadable with a new key, and "
            "there is no re-key command. On a new install, replace it before "
            "storing anything, with `python3 -c \"import secrets; "
            "print(secrets.token_hex(32))\"`."
        ),
    )


def _unencrypted_backups_clause(config: "Config") -> str:
    """What a missing master key costs the database backups, or ``""``.

    Backups take their key from the master key, so with none they go out as
    plain gzip. Said only where backups run and have somewhere to go.
    """
    from istota.maintenance.db_backup import backup_destination  # noqa: PLC0415

    try:
        if not config.scheduler.db_backup_enabled or backup_destination(config) is None:
            return ""
    except Exception:  # noqa: BLE001 - a check never raises
        return ""
    return (
        "; database snapshots and config copies also leave the host "
        "unencrypted, and encrypting them needs this key"
    )


def _stored_secret_count(config: "Config") -> int:
    """How many rows the ``secrets`` table holds, or ``-1`` if unreadable.

    Three values, not two, because the third is what keeps the softening above
    honest: ``0`` is an *observed* empty store, ``-1`` is a question this could
    not settle, and only the first is evidence that nothing is currently
    unreachable.

    Every row, not the rows of currently-configured users the way
    :func:`_native_key_holders` scopes its count. The questions differ. That
    one asks "does this user hold a native brain key", where a row left behind
    by a removed user would report a credential nobody has; this asks "is
    anything in here now undecryptable", and a stale row is exactly as
    undecryptable as a live one. Counting all of them also avoids the trap that
    scoping carries here: ``config.users`` can be empty on a shape whose rows
    are real, and an empty scope would then read as an empty store and soften
    the verdict on the deployment that most needs it.

    Through :func:`~istota.lib.sqlite_util.connect_read_only` like every other
    database-touching check here, for the half of
    :func:`_native_key_holders`'s reason that survived ISSUE-458: an ordinary
    read-write open would, against a missing file, create a zero-byte database
    that later reads as corruption rather than as absence. The ``-wal`` /
    ``-shm`` half was backwards — a read-write open removes those on last close
    — which is why that helper opens ``mode=rw`` and withholds the write with a
    pragma instead of opening ``mode=ro``.

    Never decrypts and never selects ``encrypted_value``, so no ciphertext
    enters this process. Never raises — one caller is the daemon's boot
    sequence — and an unreadable table is ``-1`` rather than nought, which is
    the direction that reports a problem rather than hiding one.
    """
    conn = None
    try:
        db_path = Path(getattr(config, "db_path", "") or "")
        if not db_path.name or not db_path.exists():
            return -1
        conn = sqlite_util.connect_read_only(db_path)
        row = conn.execute("SELECT COUNT(*) FROM secrets").fetchone()
        return int(row[0]) if row else -1
    except Exception:  # noqa: BLE001 - a check never raises
        return -1
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001, S110 - nothing to do about it
                pass


def _secret_key_env_file(config: "Config") -> Path | None:
    """The secrets env file ``istota serve`` sources, if one is derivable.

    Mirrors ``cli._default_env_file``: a sibling of the config that was
    actually loaded. Restated rather than imported because ``doctor`` sits
    below ``cli`` — ``cli`` imports it — and one dotted name is a cheaper
    duplicate than the cycle.
    """
    if not config.config_path:
        return None
    return Path(config.config_path).expanduser().parent / "istota.env"


def _secret_key_from_env_file(config: "Config", var: str) -> tuple[Path | None, str]:
    """Read ``var`` out of that file, returning the path and the raw value.

    Only the *length* of what comes back is ever reported. Never raises: the
    file is optional, may be unreadable by this process, and one caller is the
    daemon's boot sequence.
    """
    env_file = _secret_key_env_file(config)
    if env_file is None:
        return None, ""
    try:
        from .serve import parse_env_text  # noqa: PLC0415

        text = env_file.read_text(encoding="utf-8")
        return env_file, parse_env_text(text).get(var, "").strip()
    except Exception:  # pragma: no cover - defensive; a check never raises
        return env_file, ""


def _secret_key_remedy(config: "Config") -> str:
    """Where the key belongs on the shape this config describes."""
    generate = (
        'generate one with `python3 -c "import secrets; '
        'print(secrets.token_hex(32))"`'
    )
    remedy = (
        f"Set ISTOTA_SECRET_KEY in the daemon's environment ({generate}). "
        f"The stack's entrypoint keeps one in /data/.secret_key, or reads the "
        f"`istota_secret_key` secrets file when the VM holds it there."
    )
    # The real path, not a default: `istota serve` reads the env file beside
    # whatever config it was given. Only a checkout running `auth = "none"`
    # is served that way; on the stack nothing reads that file.
    env_file = _secret_key_env_file(config)
    if env_file is not None and config.web.has_method("none"):
        remedy += f" `istota serve` on a checkout also reads it from {env_file}."
    return remedy


#: How much of a user id a vault finding may carry. The ids come from
#: ``config.toml`` rather than from the vault file, so this bounds a log line
#: rather than defending a boundary — but the same result is rendered into the
#: admin Health pane, and a newline in a TOML key would forge a row of it.
_VAULT_LABEL_CHARS = 64


def check_credential_backup(config: "Config", probe: bool) -> list[CheckResult]:
    from contextlib import closing
    import sqlite3
    from istota.credentials import backup_export
    name = "security.credential_backup"
    if not config.db_path.exists():
        return [CheckResult(name, SKIP, "No credential backup recipients registered")]
    try:
        with closing(sqlite_util.connect_read_only(config.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            states = [backup_export.last_run(conn, uid) for uid in config.users
                      if backup_export.recipient_for(conn, uid)]
    except Exception:
        return [CheckResult(name, WARN, "Credential backup status is unavailable", "Check the framework database.")]
    if not states:
        return [CheckResult(name, SKIP, "No credential backup recipients registered")]
    interval = config.scheduler.credential_backup_interval
    if interval <= 0:
        return [CheckResult(name, WARN, "Credential backups are disabled", "Set scheduler.credential_backup_interval above zero.")]
    stale = 0
    for state in states:
        try:
            age = time.time() - datetime.fromisoformat(state["at"]).timestamp()
            healthy = state["outcome"] in ("ok", "empty") and age <= 2 * interval
        except (TypeError, ValueError, KeyError):
            healthy = False
        stale += not healthy
    if stale:
        return [CheckResult(name, WARN, f"{stale} credential backups failed or are overdue",
                            "Check Settings → Credentials and the scheduler backup log.")]
    return [CheckResult(name, OK, f"{len(states)} credential backups are current")]


def check_admins(config: "Config", probe: bool) -> CheckResult:
    """An empty admin set on a config with two or more users (#745).

    ``Config.is_admin`` reads that state as "nobody is admin", so admin-only
    work (``command`` cron jobs, subtasks, the forge token in `[developer]`)
    stops for everyone with nothing else saying why. Reads config only.
    """
    name = "security.admins"
    users = len(config.users)
    admins = len(config.admin_users)
    if admins:
        return CheckResult(name, OK, f"{admins} admin(s) named for {users} user(s)",
                           scope=DEPLOYMENT)
    if users <= 1:
        return CheckResult(
            name, OK, f"{users} user(s) and no admins file: the sole user is admin",
            scope=DEPLOYMENT,
        )
    path = os.environ.get("ISTOTA_ADMINS_FILE", "/etc/istota/admins")
    return CheckResult(
        name, FAIL,
        f"{users} users configured and the admin set is empty: nobody is admin",
        remedy=f"Name the administrator user ids, one per line, in the admins file "
               f"({_named_path(path)}; set by ISTOTA_ADMINS_FILE, /data/config/admins "
               f"on the stack), then restart the daemon.",
        scope=DEPLOYMENT,
    )


def check_inline_credentials(config: "Config", probe: bool) -> CheckResult:
    """Installation credentials held in plain text in ``config.toml``.

    Each one has a secret file; an inline value still works but sits in the
    config file. Reads the file the daemon loaded as a document and reports
    paths and file names only, never a value, and an unreadable file by its
    error class alone, since a TOML error can quote the line it failed on.
    """
    name = "security.inline_credentials"
    path = getattr(config, "config_path", None)
    if not path:
        return CheckResult(name, SKIP, "this process built its config in memory, so there "
                           "is no config.toml to read", scope=DEPLOYMENT)
    try:
        import tomli  # noqa: PLC0415

        from istota.config_editor.edits import inline_file_credentials  # noqa: PLC0415

        with open(path, "rb") as handle:
            document = tomli.load(handle)
        inline = inline_file_credentials(document)
    except Exception as exc:
        return CheckResult(
            name, WARN,
            f"the config file could not be read for inline credentials: {type(exc).__name__}",
            remedy="Fix the config file the daemon was started with.",
            scope=DEPLOYMENT,
        )
    if not inline:
        return CheckResult(name, OK, "no installation credential is stored in config.toml",
                           scope=DEPLOYMENT)
    listed = ", ".join(f"{'.'.join(key)} ({file})" for key, file in inline)
    return CheckResult(
        name, WARN,
        f"{len(inline)} installation credential(s) stored in config.toml in plain text: {listed}",
        remedy="Move each one into its secret file: Admin > Configuration, Move to secret file. "
               "A copy whose secret file is already set is ignored and can be removed.",
        scope=DEPLOYMENT,
    )


def check_signup_tags(config: "Config", probe: bool) -> CheckResult:
    """Warn if a receiving address is open after its credential was removed."""
    name = "security.signup_tags"
    try:
        from . import db
        with db.get_db(config.db_path) as conn:
            pending = conn.execute(
                "SELECT COUNT(*) FROM signup_tags WHERE opened_at IS NULL"
            ).fetchone()[0]
            pending += conn.execute(
                "SELECT COUNT(*) FROM email_aliases WHERE purpose = 'signup' "
                "AND status = 'reserved' AND created_at <= datetime('now', '-5 minutes')"
            ).fetchone()[0]
            missing = conn.execute(
                "SELECT COUNT(*) FROM (SELECT user_id, slug FROM signup_tags "
                "WHERE closed_at IS NULL AND opened_at IS NOT NULL "
                "UNION ALL SELECT user_id, service FROM email_aliases "
                "WHERE purpose = 'signup' AND status = 'live') AS t "
                "WHERE NOT EXISTS (SELECT 1 FROM secrets AS s WHERE s.user_id = t.user_id "
                "AND s.service = 'vault_entries' AND s.key = 'generated_' || t.slug)"
            ).fetchone()[0]
    except Exception as exc:
        return CheckResult(
            name, WARN, f"could not inspect signup tags: {type(exc).__name__}",
            remedy="restart the scheduler (or run `istota init`) so the framework database "
                   "has the signup_tags table, then `istota doctor --only runtime.framework_db` "
                   "if it still fails",
            scope=DEPLOYMENT,
        )
    if missing or pending:
        return CheckResult(
            name, WARN,
            f"{missing} open signup address(es) have no credential; {pending} pending",
            remedy="review generated credentials and retire unused accounts. A "
                   "pending plus-tag address older than five minutes is "
                   "reconciled on the next create for that name, and a pending "
                   "alias is deleted by the scheduler's cleanup",
            scope=DEPLOYMENT,
        )
    return CheckResult(name, OK, "open signup addresses have credentials", scope=DEPLOYMENT)


#: The three things that can be wrong with one user's ``vault_path``, and the
#: sentence that says what to do about each. A result names only the classes it
#: found: the remedy for a refusal is a config edit and the remedy for a missing
#: file is not, so a result carrying both has to carry both sentences.
_VAULT_PATH_REMEDIES = {
    "refused": (
        "Correct [users.<id>] vault_path in config.toml. A relative path "
        "resolves under that user's own workspace directory and may not leave "
        "it; an absolute one is a host path and must resolve outside every "
        "tree a task sandbox can write, which includes another user's "
        "workspace."
    ),
    "file": (
        "Check the file on the user's own device and the state of the "
        "workspace mount — an empty file is what a sync caught mid-write "
        "looks like."
    ),
    "aimed": (
        "Point that vault_path at the KDBX file rather than into the framework "
        "database's own directory. Nothing is exposed — the reader gets bytes "
        "that are not a KeePass database and reports a corrupt vault — but the "
        "notification will describe the wrong problem."
    ),
    "folder": (
        "Put a .kdbx file in the user's vault folder, or — where there are "
        "several — choose one from Settings, Credentials. Neither state "
        "is broken and neither is an operator's to fix; the user's own card "
        "asks for exactly this."
    ),
}


def check_skill_proxy(config: "Config", probe: bool) -> list[CheckResult]:
    """The skill proxy's two independent facts.

    ``security.skill_proxy`` — the ``istota-skill`` entry point resolves on the
    daemon's own PATH. The proxy spawns it per call; an unresolvable one turns
    every skill CLI into a command-not-found inside somebody's task.

    ``security.skill_proxy.forge_posture`` — the wording is preserved from
    ``_validate_forge_clis`` because it is a security posture statement, not a
    bug report: with the proxy off the forge token sits in the environment the
    model's own shell inherits rather than being injected per call.
    """
    results: list[CheckResult] = []
    enabled = getattr(config.security, "skill_proxy_enabled", True)

    if not enabled:
        results.append(
            CheckResult(
                "security.skill_proxy",
                SKIP,
                "[security] skill_proxy_enabled = false",
            )
        )
    else:
        path = shutil.which("istota-skill")
        if path is None:
            results.append(
                CheckResult(
                    "security.skill_proxy",
                    FAIL,
                    "the skill proxy is enabled but `istota-skill` is not on the daemon's PATH",
                    remedy=(
                        "Install the package so its console scripts are on PATH "
                        "(the docker image sets ENV PATH for exactly this)."
                    ),
                )
            )
        else:
            results.append(
                CheckResult("security.skill_proxy", OK, f"istota-skill resolves to {path}")
            )

    dev, reason = _dev_gate(config)
    if dev is None:
        posture_reason = reason
    elif enabled:
        posture_reason = "the skill proxy is enabled; tokens are injected per call"
    else:
        posture_reason = _forge_token_gate(config)

    if posture_reason:
        results.append(
            CheckResult("security.skill_proxy.forge_posture", SKIP, posture_reason)
        )
    else:
        results.append(
            CheckResult(
                "security.skill_proxy.forge_posture",
                WARN,
                (
                    "[security] skill_proxy_enabled = false, so the token of a user's Git "
                    f"account is in the environment of that user's tasks; {_names(_FORGE_BINARIES)} will "
                    "work — the policy grants them the ambient token — but that token is "
                    "readable by anything else the task runs, instead of being injected per call"
                ),
                remedy="Enable the skill proxy to keep the token out of the task environment.",
            )
        )
    return results


def _sandbox_in_force_clause(config: "Config", probe: bool) -> str:
    """Whether the sandbox the operator asked for is actually in force.

    Appended to the credential finding rather than gating it, because the two
    facts are independent and only one of them is in doubt. The credentials are
    in the task environment on the strength of ``skill_proxy_enabled`` alone —
    ``_split_credential_env`` runs only inside the proxy branch of
    ``execute_task`` — so that half is established whatever bubblewrap does
    here. What the sandbox state changes is how much the exposure costs, which
    is a clause, not a condition.

    Three states, resolved by :func:`_deployment_sandboxing`: in force, not in
    force, and not established on this run. The third is why the answer is
    not a bool — a check whose subject is a boundary must not report "fine"
    where it did not look, and must not assert an exposure it did not observe.

    Never raises: every branch returns a clause, so the caller appends
    unconditionally.
    """
    effective, why = _deployment_sandboxing(config, probe)
    if effective is None:
        return (
            f"{why}, so whether the sandbox is actually in force is "
            "unestablished"
        )
    if effective:
        return (
            "the sandbox is in force, so they sit inside the boundary that was "
            "switched on to keep them out"
        )
    return (
        "bubblewrap does not work here (see runtime.bwrap), so the task is "
        "unconfined as well and every credential on the host is reachable"
    )


_PTRACE_SCOPE = Path("/proc/sys/kernel/yama/ptrace_scope")


def _ptrace_scope(path: Path = _PTRACE_SCOPE) -> int | None:
    """Yama's ``ptrace_scope``: ``0`` where Yama is absent, ``None`` off Linux."""
    if platform.system() != "Linux":
        return None
    try:
        return int(path.read_text().strip())
    except FileNotFoundError:
        return 0
    except (OSError, ValueError):
        return None


def check_credential_library(config: "Config", probe: bool) -> CheckResult:
    """Check optional credential file libraries without loading secret material."""
    import importlib.util

    from istota.credentials import kdbx_import

    missing = kdbx_import.missing_libraries()
    try:
        pyrage = importlib.util.find_spec("pyrage") is not None
    except (ImportError, ValueError):
        pyrage = False
    if not pyrage:
        missing.append("pyrage")
    return CheckResult("security.credential_library", WARN if missing else OK,
        "missing credential libraries: " + ", ".join(missing) if missing else "credential libraries are available",
        remedy="Install the vault extra: uv sync --extra vault." if missing else "",
        scope=IMAGE)


def check_secret_key_separation(config: "Config", probe: bool) -> CheckResult:
    """Compare key-file locations with database and backup roots, without reading keys."""
    from contextlib import closing
    from istota.maintenance.db_backup import backup_destination
    roots = [Path(config.db_path).resolve().parent]
    destination = backup_destination(config)
    if destination is not None:
        roots.append(destination.resolve())
    files = [_STACK_KEY_FILES[0], _secret_key_env_file(config)]
    colocated = []
    for path in files:
        if path is not None and path.is_file():
            resolved = path.resolve()
            if any(is_within(resolved, root) for root in roots):
                colocated.append(str(path))
    detail = ("secret key file shares the database or backup tree: " + ", ".join(colocated)
              if colocated else "secret key files are outside the database and backup trees, or supplied by the environment")
    try:
        with closing(sqlite_util.connect_read_only(config.db_path)) as conn:
            registered = conn.execute("SELECT 1 FROM istota_kv WHERE namespace='_credential_backup' AND key='recipient' LIMIT 1").fetchone()
        if not registered:
            detail += "; scheduled credential backups are off (no recipient registered)"
    except Exception:
        detail += "; credential backup recipients could not be checked"
    return CheckResult("security.key_separation", WARN if colocated else OK, detail,
        remedy="Back up the secret key separately from the database and its backups, or enable an age credential backup." if colocated else "")


#: The stack's master key and the web-only token key, as the entrypoint writes
#: them (0600, uid 10001). The first is also `security.key_separation`'s.
_STACK_KEY_FILES = (Path("/data/.secret_key"), Path("/data/.web_token_key"))

#: Where compose mounts the secret files `istota setup` writes 0400.
_SECRET_FILES_DIR = Path("/run/secrets")


def check_key_file_modes(config: "Config", probe: bool) -> CheckResult:
    """Plaintext key files that a group or other account can read or write.

    Covers the master key, the web token key, the stack's secret files and the
    `istota.env` that `istota serve` sources. The other plaintext keys have
    their own checks: `push.signing_key`, `push.credentials`, `push.relay`,
    `security.credential_broker.ca`, `whatsapp.baileys_session` and
    `models.catalogue`. An empty secret file is an unused credential and is
    skipped. Stats only; never opens a file.

    A WARN rather than the push key's FAIL: the testbed writes its secret
    files 0444 on purpose (a bind mount keeps the host's owner), and a FAIL
    there would page on every run of the smoke and full tiers.
    """
    name = "security.key_file_modes"
    candidates: list[Path] = list(_STACK_KEY_FILES)
    env_file = _secret_key_env_file(config)
    if env_file is not None:
        candidates.append(env_file)
    unreadable_dir = ""
    try:
        if _SECRET_FILES_DIR.is_dir():
            candidates.extend(sorted(_SECRET_FILES_DIR.iterdir()))
    except OSError as exc:
        unreadable_dir = f"; {_SECRET_FILES_DIR} could not be listed ({type(exc).__name__})"

    checked = 0
    loose: list[str] = []
    for path in candidates:
        try:
            info = path.stat()
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
            continue
        checked += 1
        mode = stat.S_IMODE(info.st_mode)
        if mode & 0o077:
            loose.append(f"{path} ({mode:04o})")

    remedy = ("chmod 0600 each file named (0400 under secrets/ on the VM), owned by the "
              "account the daemon runs as (uid 10001 on the stack).")
    if loose:
        return CheckResult(
            name, WARN,
            f"{len(loose)} of {checked} plaintext key file(s) are open to group or others: "
            + ", ".join(loose) + unreadable_dir,
            remedy=remedy,
        )
    if unreadable_dir:
        return CheckResult(name, WARN, f"{checked} key file(s) are private{unreadable_dir}",
                           remedy=f"Check that {_SECRET_FILES_DIR} is readable by the daemon's account.")
    if not checked:
        return CheckResult(name, SKIP, "no plaintext key file at the known places; keys come from "
                           "the environment")
    return CheckResult(name, OK, f"{checked} plaintext key file(s), none open to group or others")


def _looks_like_fernet(value: object) -> bool:
    """Whether a stored cell has the shape of a Fernet token, without a key.

    base64url of version byte 0x80, an 8-byte time, a 16-byte IV, at least one
    16-byte cipher block and a 32-byte HMAC. A plaintext OAuth token
    (`ya29.…`, `1//…`) is never that shape.
    """
    if isinstance(value, bytes):
        try:
            value = value.decode("ascii")
        except UnicodeDecodeError:
            return False
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", value):
        return False
    try:
        raw = base64.urlsafe_b64decode(value)
    except (ValueError, binascii.Error):
        return False
    return len(raw) >= 73 and raw[0] == 0x80 and (len(raw) - 57) % 16 == 0


def check_google_oauth_sealed(config: "Config", probe: bool) -> CheckResult:
    """Rows in `google_oauth_tokens` whose tokens are not sealed.

    `db._migrate_google_oauth_encryption` seals plaintext rows at `istota init`,
    and only when the master key is there, so an install that had none at
    boot keeps them as written. Judged by shape, so it needs no key and
    decrypts nothing; a count, never a user id.
    """
    import sqlite3
    from contextlib import closing

    name = "security.google_oauth_sealed"
    db_path = Path(getattr(config, "db_path", "") or "")
    if not db_path.name or not db_path.exists():
        return CheckResult(name, SKIP, "no framework database")
    try:
        with closing(sqlite_util.connect_read_only(db_path)) as conn:
            rows = conn.execute(
                "SELECT access_token, refresh_token FROM google_oauth_tokens"
            ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return CheckResult(name, SKIP, "no google_oauth_tokens table")
        return CheckResult(name, WARN, f"could not read Google OAuth tokens: {type(exc).__name__}",
                           remedy="Check the framework database (`istota doctor --only runtime.framework_db`).")
    except Exception as exc:  # noqa: BLE001 - a check never raises
        return CheckResult(name, WARN, f"could not read Google OAuth tokens: {type(exc).__name__}",
                           remedy="Check the framework database (`istota doctor --only runtime.framework_db`).")
    if not rows:
        return CheckResult(name, OK, "no Google OAuth tokens stored")
    unsealed = sum(1 for access, refresh in rows
                   if not (_looks_like_fernet(access) and _looks_like_fernet(refresh)))
    if not unsealed:
        return CheckResult(name, OK, f"{len(rows)} Google OAuth row(s), every token sealed")
    from istota.credentials import store as secrets_store  # noqa: PLC0415

    if secrets_store.secret_key_available():
        remedy = ("Restart the daemon: `istota init` seals plaintext rows at start. If they stay, "
                  "the user disconnects and reconnects Google.")
    else:
        remedy = ("Set ISTOTA_SECRET_KEY (see security.secret_key) and restart the daemon, which "
                  "seals them; until then they are plain text in the database and its snapshots.")
    return CheckResult(
        name, WARN,
        f"{unsealed} of {len(rows)} Google OAuth row(s) hold a token that is not sealed",
        remedy=remedy,
    )


def check_credential_isolation(config: "Config", probe: bool) -> CheckResult:
    """Report existing vaults blocked by the multi-user isolation policy."""
    from istota.credentials import names as secrets_vault

    name = "security.credential_isolation"
    if not secrets_vault.vault_has_other_users(config):
        return CheckResult(name, SKIP, "single-user credential deployment")
    effective, why = _deployment_sandboxing(config, probe)
    if effective:
        return CheckResult(name, OK, "vault users are separated by the sandbox")
    if effective is None:
        return CheckResult(
            name, WARN, "vault isolation could not be established: " + why,
            remedy="Run `istota doctor --only security.credential_isolation` on the host.",
        )
    if config.security.allow_unsandboxed_multi_user_vaults is True:
        return CheckResult(
            name, WARN,
            "the operator allowed unsandboxed multi-user vaults; same-uid tasks "
            "can access another user's credentials",
            remedy="Enable a working sandbox to separate users' tasks.",
        )
    return CheckResult(
        name, FAIL, secrets_vault.VAULT_ISOLATION_REASON,
        remedy="Enable a working sandbox or explicitly accept the exposure, then restart services.",
    )


def check_wallet(config: "Config", probe: bool) -> list[CheckResult]:
    """Report wallet readiness without exposing card metadata or changing rows."""
    import sqlite3
    from istota.credentials import store, names as vault

    prefix = "security.wallet"
    results = []
    if not vault.vault_has_other_users(config):
        results.append(CheckResult(prefix + ".isolation", OK, "single-user wallet deployment"))
    else:
        effective, why = _deployment_sandboxing(config, probe)
        if effective:
            results.append(CheckResult(prefix + ".isolation", OK, "wallet users are separated by the sandbox"))
        elif config.security.allow_unsandboxed_multi_user_vaults is True:
            results.append(CheckResult(
                prefix + ".isolation", WARN,
                "the operator allowed unsandboxed multi-user wallets; same-uid tasks can access another user's cards",
                remedy="Enable a working sandbox to separate users' tasks.",
            ))
        elif effective is None:
            results.append(CheckResult(
                prefix + ".isolation", WARN, "wallet isolation could not be established: " + why,
                remedy="Run `istota doctor --only security.wallet` on the host.",
            ))
        else:
            results.append(CheckResult(
                prefix + ".isolation", FAIL, vault.VAULT_ISOLATION_REASON,
                remedy="Enable a working sandbox or explicitly accept the exposure, then restart services.",
            ))
    try:
        conn = sqlite_util.connect_read_only(config.db_path)
        try:
            rows = conn.execute(
                "SELECT number.encrypted_value, cvc.encrypted_value FROM wallet_cards AS card "
                "LEFT JOIN secrets AS number ON number.user_id=card.user_id AND number.service='wallet' "
                "AND number.key='card:' || card.id || ':number' "
                "LEFT JOIN secrets AS cvc ON cvc.user_id=card.user_id AND cvc.service='wallet' "
                "AND cvc.key='card:' || card.id || ':cvc' WHERE card.issuer='manual'"
            ).fetchall()
        finally:
            conn.close()
        # get_secret writes last_accessed_at and logs row identities on failure.
        # Doctor needs neither side effect; use the store's cipher on read-only rows.
        unreadable = 0
        fernet = None
        if rows:
            try:
                fernet = store._get_fernet()
            except Exception:
                pass
        if rows and fernet is None:
            results.append(CheckResult(
                prefix + ".cards", WARN,
                f"{len(rows)} card(s) not checked; this process could not initialize secret decryption",
                remedy="Run doctor with the daemon's secret-key environment; "
                "check security.secret_key for deployment key availability.",
            ))
        else:
            for values in rows:
                try:
                    if not all(value and fernet.decrypt(value).decode("utf-8") for value in values):
                        unreadable += 1
                except Exception:
                    unreadable += 1
            results.append(CheckResult(
                prefix + ".cards", WARN if unreadable else OK,
                f"{unreadable} of {len(rows)} card(s) have missing or undecryptable secrets",
                remedy="Restore the deployment's secret key or re-add affected cards in Wallet settings." if unreadable else "",
            ))
    except (OSError, sqlite3.Error):
        results.append(CheckResult(
            prefix + ".cards", WARN, "card counts unavailable; database not ready",
            remedy="Check database access and run `istota init` to apply schema migrations.",
        ))
    if not config.browser.enabled:
        results.append(CheckResult(prefix + ".browser", WARN, "browser is disabled; wallet cards cannot be filled",
                                   remedy="Enable the browser and deploy an image with card_fill support."))
    elif not probe:
        results.append(CheckResult(prefix + ".browser", SKIP, "browser card_fill capability was not probed"))
    else:
        import httpx

        supported = False
        try:
            # /health is management metadata: it neither selects nor starts a user's browser.
            response = httpx.get(config.browser.api_url.rstrip("/") + "/health", timeout=5.0)
            data = response.json()
            supported = response.is_success and isinstance(data, dict) and data.get("card_fill") is True
        except Exception:
            pass
        results.append(CheckResult(
            prefix + ".browser", OK if supported else WARN,
            "browser supports card_fill" if supported else "browser card_fill support could not be confirmed",
            remedy="Check browser connectivity and rebuild the browser image with card_fill support." if not supported else "",
        ))
    return results


def check_browser_api_token(config: "Config", probe: bool) -> CheckResult:
    """Whether the browser API takes the token this process holds (#884).

    The daemon and the browser read one secrets file when they start, so a file
    replaced under a running stack leaves them disagreeing, and every browse
    then fails with a 401. `/instances` selects no user and starts nothing.
    """
    name = "browser.api_token"
    if not config.browser.enabled:
        return CheckResult(name, SKIP, "browser is disabled")
    if not probe:
        return CheckResult(name, SKIP, "browser API token was not probed")
    import httpx

    from istota.browser.admission import browser_api_auth

    try:
        response = httpx.get(config.browser.api_url.rstrip("/") + "/instances",
                             headers=browser_api_auth(), timeout=5.0, follow_redirects=False)
    except httpx.HTTPError:
        return CheckResult(name, SKIP, "browser API did not answer")
    if response.status_code in (401, 503):
        return CheckResult(
            name, FAIL, f"browser API refused this process's token (HTTP {response.status_code})",
            remedy="Run `istota-stack up`, then restart the stack so the daemon and the browser "
                   "read the same secrets/istota_browser_api_token.",
        )
    return CheckResult(name, OK, "browser API accepts this process's token")


#: Days a browser's Chrome may trail the stable release before doctor warns: an
#: update cadence of days and Google's staged rollout are normal.
CHROME_TRAIL_WARN_DAYS = 7


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _browser_health(config: "Config") -> tuple[dict | None, str]:
    """`(data, "")` from the browser's `/health` as its token holder, else `(None, why)`."""
    import httpx

    from istota.browser.admission import browser_api_auth

    try:
        response = httpx.get(config.browser.api_url.rstrip("/") + "/health",
                             headers=browser_api_auth(), timeout=5.0, follow_redirects=False)
        data = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        data = None
    if not isinstance(data, dict):
        return None, "browser API did not answer"
    # /health answers a peer without the token too, with the public subset only,
    # which never carries cdp_last_error.
    if "cdp_last_error" not in data:
        return None, "browser API did not take this process's token; see browser.api_token"
    return data, ""


def check_browser_chrome_version(config: "Config", probe: bool) -> CheckResult:
    """Which Chrome the browser runs, and how long it has trailed stable (#930).

    Nothing inside the container updates Chrome, and the image installs the
    version its Dockerfile pins (#1394), so trailing for a while is a choice.
    This says how long, since every release skipped is security fixes not taken.
    The browser reports its version only to a token holder.
    """
    name = "browser.chrome_version"
    if not config.browser.enabled:
        return CheckResult(name, SKIP, "browser is disabled")
    if not probe:
        return CheckResult(name, SKIP, "browser Chrome version was not probed")
    from istota.browser import chrome_release

    data, why = _browser_health(config)
    if data is None:
        return CheckResult(name, SKIP, why)
    running_text = data.get("chrome_version")
    running = chrome_release.parse_version(running_text) if isinstance(running_text, str) else None
    if running is None:
        return CheckResult(
            name, WARN, "the browser does not report its Chrome version",
            remedy="Run `istota-stack update` to build a browser image that reports it.",
        )
    running_text = ".".join(str(part) for part in running)
    try:
        releases = chrome_release.fetch_stable_releases()
    except chrome_release.HistoryUnavailable as exc:
        return CheckResult(name, OK, f"Chrome {running_text}; Google's stable releases could not be read ({exc})")
    newest, since = chrome_release.trailing(running, releases)
    if newest is None or since is None:
        return CheckResult(name, OK, f"Chrome {running_text} is the current stable release")
    days = int((_utcnow() - since).total_seconds() // 86400)
    detail = (f"Chrome {running_text} is behind stable {newest.text}; "
              f"a newer release has been out for {days} days")
    if days > CHROME_TRAIL_WARN_DAYS:
        return CheckResult(
            name, WARN, detail,
            remedy="The image pins Chrome to a version that clears Cloudflare's challenge. "
                   "`istota-stack update` installs a newer pin once a release has one; in a "
                   f"checkout, `scripts/bump-chrome.sh {newest.text}` tests that version and moves it.",
        )
    return CheckResult(name, OK, detail)


#: How many automatic presses in a row must end still challenged, and from how
#: many sites, before doctor warns. A site that refuses this browser for its own
#: reasons is one site however often it is tried, so it never reaches two. Two
#: such sites, each tried twice as the browse skill allows, make four presses.
CHALLENGE_PRESS_WARN_RUN = 5
CHALLENGE_PRESS_WARN_SITES = 2


def check_browser_challenge_presses(config: "Config", probe: bool) -> CheckResult:
    """Whether pressing Cloudflare's checkbox still gets the browser through (#1420).

    The browser counts how its own presses ended and reports numbers and times,
    never a site or a user. This reads them and presses nothing. Cloudflare can
    change its side while the pinned Chrome stays put, which
    `browser.chrome_version` cannot see.
    """
    name = "browser.challenge_presses"
    if not config.browser.enabled:
        return CheckResult(name, SKIP, "browser is disabled")
    if not probe:
        return CheckResult(name, SKIP, "browser challenge presses were not probed")
    data, why = _browser_health(config)
    if data is None:
        return CheckResult(name, SKIP, why)
    presses = data.get("challenge_presses")
    run = presses.get("failed_in_a_row") if isinstance(presses, dict) else None
    sites = presses.get("failed_sites") if isinstance(presses, dict) else None
    if type(run) is not int or type(sites) is not int:
        return CheckResult(name, SKIP, "this browser image does not count challenge presses")

    def when(key: str) -> str | None:
        value = presses.get(key)
        if type(value) is not int:
            return None
        try:
            return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        except (OverflowError, OSError, ValueError):
            return None

    cleared = when("last_cleared_at")
    since = f"the last to clear was at {cleared}" if cleared else "none has cleared since the browser started"
    if not run:
        return CheckResult(name, OK, f"the last press of a Cloudflare challenge cleared it, at {cleared}" if cleared
                           else "no Cloudflare challenge has been pressed since the browser started")
    if run >= CHALLENGE_PRESS_WARN_RUN and sites >= CHALLENGE_PRESS_WARN_SITES:
        return CheckResult(
            name, WARN,
            f"the last {run} presses in a row left the Cloudflare challenge up, on at least {sites} sites "
            f"(latest at {when('last_failed_at') or 'an unknown time'}); {since}",
            remedy="Cloudflare may no longer accept this Chrome, or this server's address. "
                   "`istota-stack update` installs a newer Chrome pin when a release has one; in a checkout on "
                   "this network, `scripts/bump-chrome.sh --check` tests the pinned version against a live challenge.",
        )
    return CheckResult(
        name, OK, f"{run} press{'es' if run != 1 else ''} in a row left a Cloudflare challenge up; {since}. "
        f"A warning takes {CHALLENGE_PRESS_WARN_RUN}, on {CHALLENGE_PRESS_WARN_SITES} sites")


def check_room_scope_confinement(config: "Config", probe: bool) -> CheckResult:
    """Whether a guest's turn is kept out of the host's files on disk.

    A guest's turn in a shared room runs as the host with every scope withheld
    (`room_scopes.withheld_for_task`), at six seams: the prompt, the skill
    menu, the proxy's allowlist, credentials, the host-path roots and the
    sandbox mounts. The last is the only one that keeps a file out of reach of
    a shell command, and it exists only where tasks run in bubblewrap.
    Elsewhere (the shipped Docker stack, macOS, a checkout running ``istota
    serve``) a guest's turn can still read the host's workspace from disk.

    Every arm says the same of a correspondent's mail, which is not a guest
    turn: it runs as the host and withholds all but a short allowlist, which
    holds on the filesystem only where a guest's turn does.
    """
    name = "security.room_scope_confinement"
    email = (
        " A correspondent's mail on email runs as the host and withholds "
        "everything but a short allowlist; with no sandbox that is the prompt, "
        "the skills and the environment only, as for a guest."
    )
    effective, why = _deployment_sandboxing(config, probe)
    if effective:
        return CheckResult(
            name, OK, "a guest's turn is also kept out of the host's filesystem." + email,
        )
    if effective is None:
        return CheckResult(
            name, WARN, "whether a guest's turn reaches the host's filesystem "
            "could not be established: " + why + "." + email,
            remedy="Run `istota doctor --only security.room_scope_confinement` on the host.",
        )
    return CheckResult(
        name, WARN,
        "tasks run without a sandbox here, so a guest's turn in a shared room "
        "loses the host's data in the prompt, the skills and the environment "
        "only, not on the filesystem: a shell command can still read and write "
        "the host's files, CRON.md included." + email,
        remedy="Run istota on Linux with bubblewrap (the stack on a dedicated VM), "
        "or do not let guests into rooms on this deployment.",
    )


def check_credential_broker(config: "Config", probe: bool) -> list[CheckResult]:
    """Read broker readiness without generating a CA or fetching secret values."""
    import sqlite3
    from cryptography.hazmat.primitives import serialization
    from istota.credentials.broker import ca
    from istota.credentials.broker.bindings import (
        credential_groups, credential_name, get_entry_binding, grantable,
    )
    from istota.credentials.broker.grants import AUTO_GRANT_DECLINED, auto_grant_marker, get_grant
    from istota.rooms.egress import credential_approved
    from istota.sandbox import peer_process

    prefix = "security.credential_broker"
    if not config.security.credential_broker.enabled:
        return [CheckResult(prefix, SKIP, "credential broker is disabled")]
    effective, _ = _deployment_sandboxing(config, probe)
    results = [CheckResult(
        prefix + ".containment", OK if effective else WARN,
        "broker enabled with effective sandboxing" if effective else
        "broker enabled; effective sandboxing is absent or unverified, so values are not contained",
        remedy="" if effective else
        "run the stack, where bwrap runs every task; or set [security.credential_broker] enabled = false",
    ), CheckResult(
        prefix + ".proxy", OK if config.security.network.enabled else FAIL,
        "network proxy enabled" if config.security.network.enabled else
        "network proxy disabled; placeholders cannot authenticate",
        remedy="" if config.security.network.enabled else
        "set [security.network] enabled = true, or [security.credential_broker] enabled = false",
    ), CheckResult(
        prefix + ".peer_check", OK if peer_process.supported() else FAIL,
        "network proxy authenticates task process ancestry" if peer_process.supported() else
        "kernel peer identity unavailable; network proxy refuses connections",
        remedy="" if peer_process.supported() else
        "run on Linux, where the proxy reads the peer with SO_PEERCRED",
    )]
    certificate = None
    try:
        state = ca.state_directory(config)
        certificate = ca.read_ca(state).certificate
    except FileNotFoundError:
        results.append(CheckResult(prefix + ".ca", WARN, "CA not created yet; it is generated at task setup",
                                   remedy="none needed before the first task; run any task to create it"))
    except Exception:
        certificate = None
        results.append(CheckResult(prefix + ".ca", FAIL, "CA is unreadable, invalid, or has unsafe ownership or permissions",
                                   remedy="delete ca-key.pem under {db dir}/credential-broker and restart the daemon to issue a new CA"))
    else:
        results.append(CheckResult(prefix + ".ca", OK, "CA is valid and private to the daemon account"))
    bundle_found = False
    if certificate is not None:
        public = certificate.public_bytes(serialization.Encoding.PEM)
        try:
            for bundle in (Path(config.temp_dir) / ".control").glob("*/task_*/trust/ca-bundle.pem"):
                if public in bundle.read_bytes():
                    bundle_found = True
                    break
        except OSError:
            pass
    results.append(CheckResult(
        prefix + ".bundle", OK if bundle_found else WARN,
        "task trust bundle includes the current broker CA" if bundle_found else
        "no current task trust bundle found; bundles are written at task setup",
        remedy="" if bundle_found else "none needed before the first task; run any task to write one",
    ))
    try:
        conn = sqlite_util.connect_read_only(config.db_path)
        conn.row_factory = sqlite3.Row
        try:
            # A vault entry is one binding row per field but one grant, so
            # count owning credentials through the broker's own lookups.
            owners: dict[str, set[str]] = {}
            for user_id, name in conn.execute("SELECT user_id, name FROM credential_bindings"):
                owners.setdefault(user_id, set()).add(credential_name(conn, user_id, name))
            gaps = []
            for user_id in sorted(owners):
                unbound = ungranted = 0
                groups = credential_groups(conn, user_id)
                for owner in owners[user_id]:
                    binding = get_entry_binding(conn, user_id, owner, groups)
                    if not grantable(binding):
                        unbound += 1
                    elif (get_grant(conn, user_id, owner) is None
                          and not credential_approved(conn, user_id, owner)
                          and auto_grant_marker(conn, user_id, owner) != AUTO_GRANT_DECLINED):
                        # A declined entry is ungranted on purpose: tagged
                        # `istota:nogrant`, or created by a task.
                        ungranted += 1
                if unbound or ungranted:
                    gaps.append(f"{user_id}: {unbound} without a site, {ungranted} without access")
        finally:
            conn.close()
        results.append(CheckResult(prefix + ".bindings", WARN if gaps else OK,
                                   "; ".join(gaps) if gaps else "no credential lacks a site or access",
                                   remedy="under Settings > Credentials, give each one a site, or let tasks read it, and access"
                                   if gaps else ""))
    except (OSError, sqlite3.Error, ValueError):
        results.append(CheckResult(prefix + ".bindings", WARN, "binding counts unavailable; database not ready",
                                   remedy="run `istota init`, then check again"))
    return results


def check_proxy_peer_check(config: "Config", probe: bool) -> CheckResult:
    """Whether the skill proxy can tell its own task's processes from others.

    The proxy serves only descendants of a pid its task registered, and it
    learns who connected from the kernel (ISSUE-550). Where neither
    ``SO_PEERCRED`` nor ``LOCAL_PEERPID`` answers, every connection is
    refused, so no skill CLI can run at all: a ``FAIL``.

    Where it works, what it cannot close is stated rather than implied. On an
    unsandboxed multi-user shape every task runs as one uid, so one task can
    rewrite a file another task executes — its credential shim, a git hook, the
    CLI's shell snapshot — and have its own code run inside that task's tree,
    where the proxy serves it. With Yama's ``ptrace_scope`` at 0 it can also
    attach and read memory. Either way cross-task isolation there is
    best-effort, which is a ``WARN`` whatever ``ptrace_scope`` says.

    Named outside the ``security.skill_proxy`` prefix on purpose, because that
    prefix runs inside every ``load_config`` and this reads the sandbox state,
    which imports the executor.
    """
    name = "security.proxy_peer_check"
    if not getattr(config.security, "skill_proxy_enabled", True):
        return CheckResult(name, SKIP, "[security] skill_proxy_enabled = false")
    from istota.sandbox import peer_process

    if not peer_process.supported():
        return CheckResult(
            name,
            FAIL,
            (
                "this host reports no peer process for a Unix socket, so the "
                "skill proxy refuses every connection and no skill CLI can run"
            ),
            remedy="Run istota on Linux or macOS, the two platforms it supports.",
        )
    effective, why = _deployment_sandboxing(config, probe)
    if effective:
        return CheckResult(
            name, OK,
            "the proxy serves only its own task's processes, and bubblewrap "
            "separates the tasks as well",
        )
    users = len(getattr(config, "users", {}) or {})
    if users > 1:
        state = why or "tasks are not sandboxed here"
        scope = _ptrace_scope()
        ptrace = (
            "; kernel.yama.ptrace_scope is 0, so one can also attach to "
            "another and read its memory"
            if scope == 0 else ""
        )
        return CheckResult(
            name,
            WARN,
            (
                f"{state}; {users} users' tasks run as one uid, so one task "
                "can rewrite a file another task executes (its credential "
                "shim, a git hook, a shell snapshot) and have its code run "
                f"inside that task's tree{ptrace}; cross-task isolation here "
                "is best-effort"
            ),
            remedy=(
                "Run the stack on a dedicated VM, where each task has its own "
                "bubblewrap namespace, or keep one user per deployment on this shape."
            ),
        )
    return CheckResult(
        name, OK,
        "the proxy serves only its own task's processes"
        + (f" ({why})" if why else ""),
    )


def check_sandbox_credentials(config: "Config", probe: bool) -> CheckResult:
    """What ``skill_proxy_enabled = false`` costs when the sandbox is on.

    ``_split_credential_env`` is called only inside the proxy branch of
    ``execute_task``, so with the proxy off every configured service credential
    — the Nextcloud password, the mail passwords, the forge tokens — stays in
    the environment handed to the model. ``load_config`` warns on exactly this
    pairing (ISSUE-393), but the boot log is read once at install; the Health
    pane and ``istota doctor`` are the surfaces an operator returns to, and
    before this check they said nothing (ISSUE-396).

    **A registry entry of its own rather than a third result inside
    ``check_skill_proxy``**, for two reasons that both come from that check
    being in ``config.CONFIG_LOAD_CHECKS``. It runs inside every
    ``load_config`` — the daemon, the web app, every CLI invocation, every
    host-side skill CLI the proxy spawns per call — which forbids reaching
    ``istota.executor`` for ``effective_sandboxing``
    (``TestConfigLoadPathStaysCheap`` asserts that import never happens). And
    ``_validate_forge_clis`` logs every WARN those checks return, which would
    print this finding beside the ISSUE-393 warning already on that path,
    twice per load.

    **Gated on the pairing, not on the proxy alone.** Both switches off together
    is a deliberate trust decision for a single user — the task runs unconfined as the daemon user, and removing a
    variable from an environment it can read out of ``/proc`` anyway is
    decorative. That shape stays silent here as it does in the warning.

    ``DEPLOYMENT`` scope, which is also what keeps the image tier out of it: a
    posture an operator chose must not turn a tier red, and ``--scope image``
    never selects this.

    **It overlaps ``security.skill_proxy.forge_posture`` and both are kept.**
    A deployment with the developer skill, a forge token and this pairing gets
    two WARNs for one setting. They answer different questions: that one fires
    with the sandbox off as well, and names a specific token an operator can go
    and rotate; this one is about the whole credential set and only where there
    is a boundary for it to sit inside. Narrowing the forge check to the
    sandbox-off case would remove the rotate-this-token line from the
    deployment most likely to need it, which is a change to a security warning's
    coverage rather than part of adding a missing one.

    **It does not gate on a credential actually being configured**, unlike
    ``forge_posture``'s ``_forge_token_gate``. The subject is the posture, not
    an inventory: a credential added to a running deployment lands in the task
    environment with nothing new to warn about, so a check that went quiet on
    an empty set would be silent for exactly as long as it took to become
    wrong. The sentence stays conditional — "every *configured* credential" —
    so it asserts nothing about how many there are.
    """
    sandbox = getattr(config.security, "sandbox_enabled", False)
    proxy = getattr(config.security, "skill_proxy_enabled", True)

    if not sandbox:
        return CheckResult(
            "security.sandbox_credentials",
            SKIP,
            (
                "[security] sandbox_enabled = false; the task runs unconfined "
                "by design, so there is no boundary for a credential to sit "
                "inside"
            ),
        )
    if proxy:
        return CheckResult(
            "security.sandbox_credentials",
            OK,
            (
                "the skill proxy is enabled; service credentials are injected "
                "per call and are not in the task environment"
            ),
        )

    # Deliberately *not* the load_config warning's opening phrase. That message
    # begins "[security] sandbox_enabled with skill_proxy_enabled = false", and
    # `tests/test_config.py::TestTheSandboxWithoutTheProxyWarning` filters
    # `caplog` on exactly that substring. A byte-identical prefix here would not
    # fail anything today — this check is off the config-load path — but the
    # moment it were moved onto it those filters would match two records and
    # weaken to `any(...)` over both rather than turning red. The settings are
    # named in the other order, so both remain greppable and neither collides.
    detail = (
        "[security] skill_proxy_enabled = false with sandbox_enabled = true: "
        "every configured service credential stays in the task environment, "
        "readable by the model"
    )
    detail = f"{detail} — {_sandbox_in_force_clause(config, probe)}"
    return CheckResult(
        "security.sandbox_credentials",
        WARN,
        detail,
        remedy=(
            "Enable the skill proxy ([security] skill_proxy_enabled = true) so "
            "credentials are injected per call, or turn the sandbox off if this "
            "is a trusted single-user checkout."
        ),
    )


# The one repair line for a deployment that asked for a sandbox and did not get
# one. It names both hosts because an operator meets this on either and the fix
# differs: a container needs the two `security_opt` settings the shipped
# `docker/docker-compose.yml` does not grant, a bare-metal host needs
# unprivileged user namespaces. A remedy naming one sends half its readers to
# the wrong file.
_SANDBOX_EFFECTIVE_REMEDY = (
    "On Docker, give the daemon service the run contract docker-compose.yml "
    "ships: security_opt seccomp=./istota/seccomp-istota.json, "
    "apparmor=istota (with docker/istota/apparmor-istota loaded where AppArmor "
    "is enabled) and systempaths=unconfined — the profiles let bubblewrap "
    "create the namespace and mount inside it, and the last lets it mount a "
    "procfs. seccomp:unconfined also works and drops the syscall denylist. On "
    "a host, allow unprivileged user namespaces "
    "(sysctl kernel.unprivileged_userns_clone=1) and install a working "
    "bubblewrap. Or set [security] sandbox_enabled = false to say the "
    "deployment is deliberately unconfined."
)


def check_sandbox_effective(config: "Config", probe: bool) -> CheckResult:
    """Whether the sandbox the operator asked for is actually in force.

    ``runtime.bwrap`` answers whether bubblewrap is installed and runnable, and
    that is all it answers. On the shipped Docker stack the binary is present
    and runs, ``sandbox_enabled`` reads true, and every task still runs with the
    daemon's own filesystem access, because ``docker-compose.yml`` grants
    neither ``seccomp:unconfined`` nor ``systempaths=unconfined`` and the
    namespace probe fails (ISSUE-381). Both hand-rolled health probes report
    "Sandbox (bwrap): PASS" on exactly that deployment, and so did every doctor
    surface before this check.

    **A check of its own rather than a capability arm on ``check_bwrap``, and
    the reason is scope.** "Is bubblewrap installed and runnable" is a property
    of the *image*; "can this host create a namespace" is a property of the
    *deployment* — the container's ``security_opt``, the host's sysctl. Folding
    the second into the first would fail every correct image:
    ``tests/image/test_istota_image.py::TestGroupATheDoctorUmbrella::test_no_check_fails``
    runs ``istota doctor --json --scope image`` inside a bare ``docker run``
    with no ``security_opt``, ``cmd_doctor`` passes ``probe=True``
    unconditionally, and ``istota setup`` writes ``sandbox_enabled``
    true. ``DEPLOYMENT`` scope is filtered out before invocation, so the image
    tier never reaches this, and an operator running the whole registry gets
    both lines with the remedy on the one that has a repair.

    **Three states, not two**, resolved by :func:`_deployment_sandboxing` and
    shared with ``_sandbox_mask_availability`` and ``_sandbox_in_force_clause``.
    Under ``probe=False`` the answer would cost a spawn, so it comes from
    ``effective_sandboxing_if_known`` — warm in the daemon, which probes at
    start-up — and a genuinely cold memo is reported as unestablished rather
    than as either answer. A boundary check must not pass on a question it could
    not settle, and must not assert an exposure it did not observe.

    **Run from inside a task's own sandbox it settles nothing, and says so.**
    The probe fails in there on the nesting depth rather than on any capability
    the deployment lacks, so this reported every task unsandboxed from inside a
    confined one and exited 1 about a working boundary. That arm is a ``SKIP``,
    not the ``WARN`` the other two unestablished causes get: probing again is
    what settles those, and nothing settles this one from here. See
    :func:`_deployment_sandboxing` for why the marker rather than the probe's
    stderr answers it, and for the two consequences of that choice.

    Not in ``DEEP_CHECKS``: ``effective_sandboxing`` memoizes its probe and the
    daemon has already paid for it during prompt assembly, so inside the daemon
    this costs nothing. Its consumers today are the four that run the registry
    — ``cli.cmd_doctor``, the scheduler's start-up report and hourly sweep, and
    the admin Health pane. Being free is also what will let a surface on a
    per-user cadence afford it, where ``sandbox.masks`` — which builds a real
    namespace — could not.

    **On the shipped Docker stack the FAIL is permanent rather than drift**, and
    that is accepted rather than overlooked. ``scheduler.run_startup_checks``
    alerts on every failure unconditionally, where the hourly sweep alerts only
    on a transition, so that deployment gets one alert per daemon start until it
    grants the two settings or turns the sandbox off. Reporting a real
    unconfined deployment quietly would be the ISSUE-381 defect with a flag on
    it; the CHANGELOG says so where an operator meets it.

    ``SKIP`` when ``sandbox_enabled`` is false: the operator turned it off and
    knows, and ``check_bwrap`` skips on the same setting.
    """
    name = "security.sandbox_effective"
    if not getattr(config.security, "sandbox_enabled", False):
        return CheckResult(
            name,
            SKIP,
            (
                "[security] sandbox_enabled = false; the deployment is "
                "deliberately unconfined, so there is nothing to be in force"
            ),
        )

    effective, why = _deployment_sandboxing(config, probe)
    if effective is None:
        if _sandbox_probe_is_nested():
            # SKIP rather than WARN: this process can never settle the question,
            # so there is nothing for the reader to act on and a warning on every
            # doctor run a task makes is noise. The two remaining unestablished
            # causes are settled by probing, so they stay a WARN with the line
            # that says so.
            return CheckResult(
                name,
                SKIP,
                f"{why}, so whether tasks are confined cannot be answered here",
                remedy=(
                    "Run `istota doctor` on the host as the daemon user; a "
                    "probe from inside a task's own sandbox cannot answer it."
                ),
            )
        return CheckResult(
            name,
            WARN,
            (
                f"[security] sandbox_enabled is set but {why}, so whether "
                "tasks are confined is unknown"
            ),
            remedy=(
                "Run `istota doctor`, which probes, to settle it. "
                + _SANDBOX_EFFECTIVE_REMEDY
            ),
        )
    if not effective:
        return CheckResult(
            name,
            FAIL,
            (
                "[security] sandbox_enabled is set but a bubblewrap namespace "
                "could not be created here, so every task runs unsandboxed "
                "with the daemon's own filesystem access"
            ),
            remedy=_SANDBOX_EFFECTIVE_REMEDY,
        )
    # Hedged to what was actually observed, like the two branches above it.
    # `effective_sandboxing` is the flag and a process-memoized capability
    # probe, which may have run some time ago; "tasks run sandboxed" would be
    # asserting a live property from a cached one, and this is the line an
    # operator quotes back.
    return CheckResult(
        name,
        OK,
        "bubblewrap can create a namespace here, so tasks are confined by the sandbox",
    )


#: Runs in the `claude` CLI's place. Prints what became of a connection to the port it is
#: given on 127.0.0.1, and what its proxy answers to a CONNECT it must refuse.
_CLI_NETWORK_PROBE = """
import json, os, socket, sys
try:
    socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=3).close()
    direct = "connected"
except OSError as exc:
    direct = type(exc).__name__
proxy = int(os.environ["https_proxy"].rpartition(":")[2])
try:
    with socket.create_connection(("127.0.0.1", proxy), timeout=3) as sock:
        sock.sendall(f"CONNECT {sys.argv[2]} HTTP/1.1\\r\\n\\r\\n".encode())
        answer = sock.recv(4096).split()[1].decode()
except (OSError, IndexError):
    answer = "nothing"
print(json.dumps([direct, answer]))
"""

_CLI_NETWORK_REMEDY = (
    "Runs on the claude_code brain fail while their namespace cannot be set up. "
    "Give the daemon service the run contract docker-compose.yml ships, and look "
    "in the daemon's log for 'network namespace'."
)


def _cli_network_problem(env: dict[str, str]) -> str:
    """What is wrong with the namespace a CLI run gets, or "" when it holds."""
    import socket

    from .sandbox import cli_proxy

    with socket.create_server(("127.0.0.1", 0)) as listener:
        argv = [sys.executable, "-I", "-c", _CLI_NETWORK_PROBE,
                str(listener.getsockname()[1]), cli_proxy.PROBE_TARGET]
        with cli_proxy.held_to_endpoint(argv, env, cwd="/", namespace=True) as held:
            with subprocess.Popen(
                held.argv, env=held.env, text=True, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as process:
                held.started(process.pid)
                try:
                    out, err = process.communicate(timeout=PROBE_TIMEOUT)
                except subprocess.TimeoutExpired:
                    process.kill()
                    return f"the probe timed out after {PROBE_TIMEOUT}s"
            refused = held.problem(err)
    if refused:
        return f"the CLI's network namespace could not be set up: {refused}"
    try:
        direct, answer = json.loads(out)
    except ValueError:
        return f"the probe gave no answer: {_probe_output_line(err) or '(no output)'}"
    found = []
    if direct == "connected":
        found.append("a program in the CLI's place reached a listener on the daemon's 127.0.0.1")
    if answer != "403":
        found.append(f"its proxy answered {answer} for a host that is not allowed")
    return "; ".join(found)


def check_cli_network(config: "Config", probe: bool) -> list[CheckResult]:
    """Whether a `claude` CLI run gets a network namespace, or its proxy settings alone.

    Not in ``DEEP_CHECKS``: one small program, which takes about as long as the binary
    checks. It gets no credential, and nothing it asks for is dialled. Where there is no
    namespace by choice it says so as a SKIP. A SOCKS proxy is a result of its own, since
    it stops the CLI with a namespace or without.
    """
    from .executor import build_model_cli_env
    from .sandbox import cli_proxy

    name = "security.cli_network"
    if not _reachable_kinds(config) & _CLI_BRAIN_KINDS:
        return [CheckResult(name, SKIP, "no reachable brain runs the claude CLI")]
    env = build_model_cli_env(config)
    results = [_check_cli_namespace(config, probe, env)]
    scheme = cli_proxy.unsupported_proxy(env)
    if scheme:
        results.append(CheckResult(
            f"{name}.proxy", WARN,
            f"the configured proxy is {scheme}://, which the claude CLI does not support, "
            "so it cannot reach its model endpoint",
            remedy="Name an http:// or https:// proxy, or add the endpoint's host to NO_PROXY.",
        ))
    return results


def _check_cli_namespace(config: "Config", probe: bool, env: dict[str, str]) -> CheckResult:
    from .sandbox import cli_proxy

    name = "security.cli_network"
    unheld = "the claude CLI is held to its model endpoint by its proxy settings only"
    reason = cli_proxy.turned_off(config.brain.claude_code)
    if reason is None and sys.platform != "linux":
        reason = "only Linux has network namespaces"
    if reason is not None:
        return CheckResult(name, SKIP, f"{unheld}: {reason}")
    effective, why = _deployment_sandboxing(config, probe)
    if effective is None:
        return CheckResult(name, SKIP, why)
    if not effective:
        return CheckResult(
            name, WARN, f"{unheld}: bubblewrap cannot create a namespace here",
            remedy=_SANDBOX_EFFECTIVE_REMEDY,
        )
    if not probe:
        return CheckResult(
            name, OK, "the claude CLI gets a network namespace of its own (not tried on this run)")
    try:
        problem = _cli_network_problem({"PATH": env.get("PATH", "")})
    except (OSError, subprocess.SubprocessError) as exc:
        problem = f"the probe could not be run: {exc}"
    if problem:
        return CheckResult(name, FAIL, problem, remedy=_CLI_NETWORK_REMEDY)
    return CheckResult(
        name, OK,
        "a program in the claude CLI's network namespace reaches its proxy and nothing else")


# Parameters rather than literals so a test can point the check at a tree under
# `tmp_path`, the way `sandbox/cgroup.py` takes its roots.
_CGROUP_PROC_ROOT = Path("/proc")
_CGROUP_FS_ROOT = Path("/sys/fs/cgroup")

_TASK_CGROUPS_REMEDY = (
    "In the container, the entrypoint's root phase remounts the private cgroup "
    "namespace read-write and delegates it to the daemon's uid; that needs "
    "`cgroup: private`, no bind of /sys/fs/cgroup, and CAP_SYS_ADMIN in "
    "cap_add, as docker-compose.yml ships them. On a host, the unit needs "
    "Delegate=memory pids cpu and DelegateSubgroup=supervisor."
)


def check_task_cgroups(config: "Config", probe: bool) -> CheckResult:
    """Whether each task gets a cgroup of its own with its limits written.

    Per-task resource limits are a security parity row, so a delegated root
    that does not work is a ``FAIL`` rather than the startup report's quiet
    warning. Two ways to have one: a container's root phase declares the
    namespace's root in ``ISTOTA_TASK_CGROUP_ROOT``, or a systemd unit with
    ``Delegate=``. A declared root is held to :func:`declared_root_problem`
    first, which reads the mount's root in ``/proc/self/mountinfo`` and this
    process's own cgroup path: a bind of the host's tree, and ``cgroup: host``,
    are writable and probe clean, and must never read as OK.

    ``WARN`` where nothing declares a root at all. That is a host unit without
    ``Delegate=``, or a process that is not the daemon (the web container runs
    the registry for the admin pane and has no delegated subtree of its own),
    so there is no probe to fail. ``SKIP`` off Linux and inside a task.

    The probe is three syscalls on the cgroup tree and spawns nothing, so it
    runs under ``probe=False`` too.
    """
    name = "security.task_cgroups"
    if not config.scheduler.task_cgroup_enabled:
        return CheckResult(name, SKIP, "[scheduler] task_cgroup_enabled = false")
    if not sys.platform.startswith("linux"):
        return CheckResult(name, SKIP, "cgroup v2 is Linux-only; a development checkout runs tasks uncontained")
    if _is_task_process():
        return CheckResult(
            name, SKIP,
            "run from inside a task, which has no view of the daemon's cgroup tree",
        )

    declared = os.environ.get(task_cgroup.ROOT_ENV, "")
    if declared:
        problem = task_cgroup.declared_root_problem(Path(declared), proc_root=_CGROUP_PROC_ROOT)
        if problem is not None:
            return CheckResult(
                name, FAIL,
                f"{task_cgroup.ROOT_ENV} names {declared}, but {problem}; tasks run uncontained",
                remedy=_TASK_CGROUPS_REMEDY,
            )
        root = Path(declared)
    else:
        root = task_cgroup.resolve_root(
            proc_root=_CGROUP_PROC_ROOT, cgroup_root=_CGROUP_FS_ROOT, environ={}
        )
        if root is None:
            return CheckResult(
                name, WARN,
                "no delegated cgroup subtree here (no container root declared, no "
                "systemd unit in /proc/self/cgroup); tasks run without per-task limits",
                remedy=_TASK_CGROUPS_REMEDY,
            )

    reason = task_cgroup.probe(root)
    if reason is not None:
        return CheckResult(
            name, FAIL, f"{root}: {reason}; tasks run uncontained", remedy=_TASK_CGROUPS_REMEDY,
        )
    return CheckResult(
        name, OK,
        f"{root}: a new cgroup takes memory.max and accepts members, so each task is contained",
    )


# ---------------------------------------------------------------------------
# developer.*
# ---------------------------------------------------------------------------

_FORGE_BINARIES = tuple(forge.binary for forge in FORGES)


def _forge_binary_skips(config: "Config") -> dict[str, str]:
    """Why each forge binary is not judged, "" for one that is.

    ``tea`` waits for a Gitea/Forgejo account of its own: an install from before
    it was shipped has no copy, and must not fail over a forge nobody uses.
    """
    reason = _forge_token_gate(config)
    return {
        forge.binary: reason or (_forge_token_gate(config, FORGE_GITEA) if forge.name == FORGE_GITEA else "")
        for forge in FORGES
    }


def _resolved_forge_bin(dev, name: str) -> str:
    """What the wrapper would actually exec for `name`."""
    # The leaf, not `skills.developer` — reaching the same function through the
    # skill would load it on every `load_config`, which `probe=False` exists to
    # keep cheap.
    from istota.sandbox.forge_bin import resolve_real_bin

    return resolve_real_bin(_configured_forge_bin(dev, name), name)


def _configured_forge_bin(dev, name: str) -> str:
    return getattr(dev, f"{name}_bin_path")


def check_forge_binaries(config: "Config", probe: bool) -> list[CheckResult]:
    """The binary the wrapper will exec exists and is executable.

    This is the ISSUE-263 shape exactly: ``setup_env`` wrote the wrappers, ``gh``
    resolved on PATH to one, and the wrapper's ``os.execve`` hit a path that did
    not exist and exited 6 — after clone, branch and push had all worked, so the
    skill looked configured and died only where it would publish.

    ``FAIL`` is reserved for this, because it is unambiguous and needs no
    version knowledge.
    """
    dev, reason = _dev_gate(config)
    if dev is None:
        return [
            CheckResult(f"developer.forge_binaries.{n}", SKIP, reason, scope=IMAGE)
            for n in _FORGE_BINARIES
        ]
    skips = _forge_binary_skips(config)
    results: list[CheckResult] = []
    for name in _FORGE_BINARIES:
        if skips[name]:
            results.append(CheckResult(f"developer.forge_binaries.{name}", SKIP, skips[name], scope=IMAGE))
            continue
        resolved = _resolved_forge_bin(dev, name)
        status, detail = _binary_status(resolved, probe=probe)
        results.append(
            CheckResult(
                f"developer.forge_binaries.{name}",
                status,
                detail,
                remedy=(
                    ""
                    if status == OK
                    else (
                        f"Install {name} and point [developer] {name}_bin_path at it; "
                        f"every forge command will otherwise fail at exec time."
                    )
                ),
                scope=IMAGE,
            )
        )
    return results


def check_forge_config_drift(config: "Config", probe: bool) -> list[CheckResult]:
    """The configured path is the path resolution actually returns.

    ``_resolve_real_bin``'s fallback chain is correct and load-bearing — it is
    what makes a code-only auto-update keep working — but it *hides* the stale
    ``config.toml`` that ``config.py`` used to warn about. Routing the only
    check through resolution therefore reports ``ok`` on exactly the drifted
    deployment this exists to catch.

    ``WARN``, never ``FAIL``: the deployment works. What it has lost is the
    property that its config file describes it.

    A default ``tea_bin_path`` that resolves to an installed binary is ``OK``: a
    config rendered before the key existed names nothing, so nothing in it is stale.
    """
    from istota.sandbox.forge_bin import FALLBACK_BIN

    dev, reason = _dev_gate(config)
    if dev is None:
        return [
            CheckResult(f"developer.forge_config_drift.{n}", SKIP, reason)
            for n in _FORGE_BINARIES
        ]
    skips = _forge_binary_skips(config)
    results: list[CheckResult] = []
    for name in _FORGE_BINARIES:
        if skips[name]:
            results.append(CheckResult(f"developer.forge_config_drift.{name}", SKIP, skips[name]))
            continue
        configured = _configured_forge_bin(dev, name)
        resolved = _resolved_forge_bin(dev, name)
        exists = Path(configured).exists() if configured else False
        if exists and configured == resolved:
            results.append(
                CheckResult(
                    f"developer.forge_config_drift.{name}",
                    OK,
                    f"[developer] {name}_bin_path = {configured} is what resolution returns",
                )
            )
            continue
        if name == "tea" and configured in ("", FALLBACK_BIN[name]) and Path(resolved).exists():
            results.append(
                CheckResult(
                    f"developer.forge_config_drift.{name}",
                    OK,
                    f"[developer] {name}_bin_path is at its default, and the wrapper will exec {resolved}",
                )
            )
            continue
        # Two conditions, two messages. An operator who set an explicit path that
        # does not exist gets `configured == resolved` from `_resolve_real_bin`
        # (it returns a chosen path as given rather than exec'ing something
        # else), so a single combined message reads as the self-contradicting
        # "x but the wrapper will exec x".
        if configured and configured == resolved:
            results.append(
                CheckResult(
                    f"developer.forge_config_drift.{name}",
                    WARN,
                    (
                        f"[developer] {name}_bin_path = {configured} is what the wrapper "
                        f"will exec, but nothing exists there"
                    ),
                    remedy=(
                        f"Install {name} at that path, or point {name}_bin_path at the "
                        f"real one. An explicitly chosen path is never silently replaced."
                    ),
                )
            )
            continue
        results.append(
            CheckResult(
                f"developer.forge_config_drift.{name}",
                WARN,
                (
                    f"[developer] {name}_bin_path = {configured or '(unset)'} but the wrapper "
                    f"will exec {resolved}"
                ),
                remedy=(
                    f"Edit config.toml (or `istota-stack apply` a plan) so "
                    f"{name}_bin_path names the installed binary, then restart the stack."
                ),
            )
        )
    return results


# The sentinel `forge_cli.py` carries for exactly this purpose. Matching on a
# deliberate marker rather than on docstring text: the wrapper is a verbatim
# copy of that file, whose prose happens to contain "istota" today, and an
# identity test that depends on wording flips a correct install to a failure the
# next time someone rewrites a comment.
_WRAPPER_SENTINEL = b"ISTOTA_FORGE_WRAPPER"


def _looks_like_the_wrapper(path: str) -> bool | None:
    """Whether `path` is istota's forge wrapper rather than a real forge binary.

    ``None`` means "could not tell" — an unreadable file is not evidence of a
    shadowing real binary, and reporting it as one would fail a deployment over
    a permission bit.

    Read as bytes and bounded: a real ``gh`` is a ~40MB Go binary, and reading
    it whole to answer a yes/no would be its own defect.
    """
    try:
        with open(path, "rb") as handle:
            head = handle.read(8192)
    except OSError:
        return None
    if head[:4] == b"\x7fELF":
        return False
    return _WRAPPER_SENTINEL in head


def check_forge_wrapper_shadowing(config: "Config", probe: bool) -> list[CheckResult]:
    """Nothing resolves ``gh`` / ``glab`` / ``tea`` by name to an *unexpected* binary.

    The question is not "is a real forge binary on PATH" — that is true by
    design on the Ansible shape, which is what production runs: the role
    installs the vendors' binaries into ``/usr/local/bin`` and renders those
    paths into ``config.toml``. Asserting the image's off-PATH layout everywhere
    reports a correct bare-metal host as broken, and since a ``FAIL`` alerts the
    admin allowlist, it would do so on every boot and every sweep.

    What is worth catching is a *disagreement*: something reachable as ``gh``
    that is not the binary this deployment resolved. That is the regression the
    off-PATH design exists to prevent — someone ``apt install``s gh into
    ``/usr/bin`` on the image shape, and the model's shell finds it before the
    per-task wrapper, skipping the deny policy and the per-call token injection
    that both live in the wrapper.

    So the four cases, and why each lands where it does:

    * nothing on PATH — the image shape, working as designed. ``OK``.
    * the wrapper — also fine; that is the thing meant to be found. ``OK``.
    * the same real binary resolution returned — the Ansible shape, working as
      designed. ``OK``, and the detail says which shape it is.
    * a *different* real binary — nobody intended this. ``FAIL``.
    """
    dev, reason = _dev_gate(config)
    if dev is None:
        return [
            CheckResult(f"developer.forge_wrapper_shadowing.{n}", SKIP, reason, scope=IMAGE)
            for n in _FORGE_BINARIES
        ]
    # The token gate applies here too, which the spec's gating sentence assigns
    # only to the binary and drift checks. Both of the things a shadowing
    # binary bypasses — the deny policy and the per-call token injection — exist
    # to govern a credential, so with no credential configured there is nothing
    # being bypassed. Without this gate a tokenless deployment on any host with a
    # real `gh` on PATH (every developer laptop) goes from silent today to
    # alerting, which is the exact regression the gating exists to prevent.
    skips = _forge_binary_skips(config)
    results: list[CheckResult] = []
    for name in _FORGE_BINARIES:
        if skips[name]:
            results.append(CheckResult(f"developer.forge_wrapper_shadowing.{name}", SKIP, skips[name], scope=IMAGE))
            continue
        found = shutil.which(name)
        if found is None:
            results.append(
                CheckResult(
                    f"developer.forge_wrapper_shadowing.{name}",
                    OK,
                    f"nothing on the daemon's PATH resolves `{name}`",
                    scope=IMAGE,
                )
            )
            continue
        identified = _looks_like_the_wrapper(found)
        if identified:
            results.append(
                CheckResult(
                    f"developer.forge_wrapper_shadowing.{name}",
                    OK,
                    f"`{name}` resolves to the istota wrapper at {found}",
                    scope=IMAGE,
                )
            )
            continue
        if identified is None:
            results.append(
                CheckResult(
                    f"developer.forge_wrapper_shadowing.{name}",
                    WARN,
                    f"`{name}` resolves to {found}, which could not be read to identify it",
                    remedy=(
                        f"Check the permissions on {found}. Until it can be read, whether "
                        f"it shadows the wrapper is unknown rather than fine."
                    ),
                    scope=IMAGE,
                )
            )
            continue
        resolved = _resolved_forge_bin(dev, name)
        if os.path.realpath(found) == os.path.realpath(resolved):
            results.append(
                CheckResult(
                    f"developer.forge_wrapper_shadowing.{name}",
                    OK,
                    (
                        f"`{name}` resolves to {found}, which is the binary this "
                        f"deployment resolved"
                    ),
                    scope=IMAGE,
                )
            )
            continue
        results.append(
            CheckResult(
                f"developer.forge_wrapper_shadowing.{name}",
                FAIL,
                (
                    f"`{name}` resolves on PATH to {found}, but this deployment resolved "
                    f"{resolved} — neither the wrapper nor the intended binary"
                ),
                remedy=(
                    f"Remove the unexpected {name} from PATH. Whatever is found first "
                    f"bypasses the deny policy and the per-call token injection, which "
                    f"both live in the wrapper."
                ),
                scope=IMAGE,
            )
        )
    return results


def check_forge_policy(config: "Config", probe: bool) -> CheckResult:
    """A ``forge_cli_permit`` entry that matches no rule.

    Lifted from ``_validate_forge_clis``. A hatch that silently stopped matching
    after a baseline rewording looks exactly like one that is still open, and
    otherwise surfaces as nothing at all — which is the problem.
    """
    dev, reason = _dev_gate(config)
    if dev is None:
        return CheckResult("developer.forge_policy", SKIP, reason)
    try:
        from istota.sandbox.forge_cli import unmatched_permits

        dead = unmatched_permits(
            [forge.name for forge in FORGES],
            list(dev.forge_cli_permit),
            list(dev.forge_cli_extra_denied),
        )
    except Exception as exc:  # noqa: BLE001 - never fail over a warning
        return CheckResult(
            "developer.forge_policy",
            WARN,
            f"forge_cli_permit validation could not run: {exc}",
            remedy="Check the [developer] forge_cli_permit / forge_cli_extra_denied syntax.",
        )
    if not dead:
        return CheckResult(
            "developer.forge_policy",
            OK,
            f"{len(dev.forge_cli_permit)} forge_cli_permit entrie(s), all matching a rule",
        )
    return CheckResult(
        "developer.forge_policy",
        WARN,
        f"forge_cli_permit entries matching no rule: {', '.join(repr(e) for e in dead)}",
        remedy=(
            "Check the spelling against the baseline policy before assuming the verb is "
            "permitted — the entry is turning nothing off."
        ),
    )


def _forge_rows(config: "Config") -> "tuple[int, dict[str, bool], Survey | None]":
    """How many accounts are saved, where each ``[developer]`` token stands, and what
    the rows hold, which is None without the master key. Raises what the read raises."""
    import sqlite3

    from istota.credentials import forge_accounts
    from istota.credentials import store as secrets_store

    conn = sqlite_util.connect_read_only(config.db_path)
    try:
        conn.row_factory = sqlite3.Row
        return (
            forge_accounts.count_accounts(conn),
            forge_accounts.operator_tokens(conn, config),
            forge_accounts.survey(conn) if secrets_store.secret_key_available() else None,
        )
    finally:
        conn.close()


def _forge_rows_named(rows: "Iterable[tuple[Owner, str]]") -> str:
    """``alice (GitLab), group tools (GitHub)``, ten of them at most."""
    from istota.credentials.forge_accounts import LABELS

    names = [f"{'group ' if owner.kind == 'group' else ''}{owner.id} ({LABELS[name]})"
             for owner, name in rows]
    more = f" and {len(names) - 10} more" if len(names) > 10 else ""
    return ", ".join(names[:10]) + more


def check_forge_accounts(config: "Config", probe: bool) -> CheckResult:
    """The users' own Git accounts, and what is left of the one in ``[developer]``.

    WARN for each thing an operator or a user has to do something about: a row
    that cannot be read, a server on a private address no task may reach, and a
    ``[developer]`` token that was copied and can go or cannot be copied. The
    address is judged against the set a task's requests go by, so a server the
    operator wrote anywhere in the config needs no grant. ``probe=False`` looks
    up no name. Names owners, forges and hosts, and no other value of an account.
    """
    from istota.credentials import forge_accounts
    from istota.sandbox import net_guard, service_http

    name = "developer.forge_accounts"
    dev, reason = _dev_gate(config)
    if dev is None and not config.devbox.forge_users:
        return CheckResult(name, SKIP, reason)
    if not Path(config.db_path).exists():
        return CheckResult(name, SKIP, f"no framework database at {config.db_path}")
    try:
        saved, tokens, found = _forge_rows(config)
    except Exception as exc:  # noqa: BLE001 - a check never raises
        return CheckResult(
            name, WARN, f"could not read the Git accounts ({type(exc).__name__})",
            remedy=(
                "Check `runtime.framework_db`; a missing table means the "
                "database has not been migrated, which `istota init` does."
            ),
        )

    key = "ISTOTA_SECRET_KEY"
    if found is None and (_non_daemon_env_markers() or _secret_key_from_env_file(config, key)[1]):
        return CheckResult(
            name, SKIP, f"the accounts cannot be read without {key}, which this process does not have",
        )

    def forges(names: Iterable[str]) -> str:
        return _names([forge_accounts.LABELS[forge] for forge in names])

    copied = [forge for forge, imported in tokens.items() if imported]
    waiting = [forge for forge, imported in tokens.items() if not imported]
    stuck = [forge for forge in waiting if not forge_accounts.operator_address_usable(config, forge)]
    waiting = [forge for forge in waiting if forge not in stuck]
    problems: list[tuple[str, str]] = []

    if found is None:
        lost = []
        if saved:
            lost.append(f"{saved} saved Git account(s) cannot be read")
        if waiting:
            lost.append(f"the {forges(waiting)} token in [developer] cannot be copied to the users")
        if lost:
            problems.append((f"without a usable {key}, {' and '.join(lost)}", _secret_key_remedy(config)))
    else:
        if found.unreadable:
            problems.append((
                f"no longer readable, so not used: {_forge_rows_named(found.unreadable)}",
                "The owner enters it again in Settings > Connections. If the master key was "
                "changed, putting the old one back makes every row readable.",
            ))
        from istota.executor import _network_private_hosts

        reachable = _network_private_hosts(config, ["developer"]) | set(config.developer.private_hosts)
        refused: dict[str, list[tuple[Owner, str]]] = {}
        # With development off no task goes to any of them.
        for owner, account in found.accounts if dev else ():
            if service_http.address_problem(
                account.url, consumer="developer", private_hosts=reachable,
                resolve=net_guard.resolve_host if probe else lambda host, port: [],
            ):
                refused.setdefault(service_http.host_of(account.url), []).append((owner, account.forge))
        if refused:
            problems.append((
                "on a private address with no grant, so no task can reach it: " + "; ".join(
                    f"{host}, the server of {_forge_rows_named(rows)}" for host, rows in sorted(refused.items())),
                "If you trust the server, add below [private_hosts] in config.toml: "
                + ", ".join(service_http.grant_line(host, "developer") for host in sorted(refused))
                + ". For a host already there, add the name to its list.",
            ))
    if stuck:
        problems.append((
            f"the {forges(stuck)} token in [developer] was given to nobody, because its address is "
            "not https with a valid host",
            f"Put the https address in {_names([f'developer.{forge}_url' for forge in stuck])} and restart, "
            "or remove the token and let each user connect an account in Settings > Connections.",
        ))
    if copied:
        problems.append((
            f"the {forges(copied)} token in [developer] was copied to the users' own accounts and is "
            "no longer used, so it can be removed",
            f"Remove {_names([f'developer.{forge}_token' for forge in copied])} from config.toml, or empty "
            f"{_names([f'istota_developer_{forge}_token' for forge in copied])} among the secret files. "
            "An older release still needs it, if you mean to go back to one.",
        ))
    if problems:
        return CheckResult(
            name, WARN, "; ".join(detail for detail, _ in problems),
            remedy=" ".join(remedy for _, remedy in problems),
        )

    accounts = found.accounts if found else []
    counts = [(forge, sum(account.forge == forge for _, account in accounts))
              for forge in forge_accounts.CONNECTABLE]
    detail = "no Git account is connected"
    if accounts:
        detail = f"{len(accounts)} Git account{'s' if len(accounts) > 1 else ''} connected: " + ", ".join(
            f"{count} {forge_accounts.LABELS[forge]}" for forge, count in counts if count)
    if waiting:
        detail += (f"; the {forges(waiting)} token in [developer] is copied to its users at the "
                   "daemon's next start")
    return CheckResult(name, OK, detail)


def check_gitlab_reviewer(config: "Config", probe: bool) -> CheckResult:
    """A GitLab account whose reviewer `glab` will not resolve.

    ISSUE-289. A value `glab` cannot resolve fails inside the task, where only
    the model sees it, and the merge request opens with nobody assigned, which
    is the step that puts a person in the loop. A save refuses such a name, so
    what is found here was copied from ``[developer]``, which took anything.
    WARN rather than FAIL: a merge request with no reviewer is still one.
    """
    name = "developer.gitlab_reviewer"
    dev, reason = _dev_gate(config)
    if dev is None:
        return CheckResult(name, SKIP, reason)
    try:
        found = _forge_rows(config)[2]
    except Exception as exc:  # noqa: BLE001 - `developer.forge_accounts` says what is wrong
        return CheckResult(name, SKIP, f"the Git accounts could not be read ({type(exc).__name__})")
    if found is None:
        return CheckResult(name, SKIP, "the Git accounts cannot be read without ISTOTA_SECRET_KEY")

    reviewers = [(owner, account) for owner, account in found.accounts
                 if account.forge == "gitlab" and account.reviewer]
    ids = [(owner, account.forge) for owner, account in reviewers
           if _looks_like_a_user_id(account.reviewer.strip())]
    # The recipe expands `--reviewer $GITLAB_REVIEWER` unquoted, so a space
    # splits the name.
    spaced = [(owner, account.forge) for owner, account in reviewers
              if (owner, account.forge) not in ids and any(char.isspace() for char in account.reviewer)]
    if not ids and not spaced:
        return CheckResult(name, OK, f"{len(reviewers)} GitLab account(s) name a reviewer")
    details, remedies = [], []
    if ids:
        details.append(f"the reviewer is a user id, not a username: {_forge_rows_named(ids)}")
        remedies.append(
            "`glab mr create --reviewer` resolves by username, and a GitLab username is "
            "never all digits. `glab api users/<id>` reports it."
        )
    if spaced:
        details.append(f"the reviewer contains whitespace: {_forge_rows_named(spaced)}")
        remedies.append(
            "A GitLab username has no spaces in it. This is most likely the reviewer's display name."
        )
    remedies.append("The user enters the username in Settings > Connections.")
    return CheckResult(name, WARN, "; ".join(details), remedy=" ".join(remedies))


def check_forge_transport(config: "Config", probe: bool) -> CheckResult:
    """A forge address in ``[developer]`` that no Git account can be connected at.

    It is the address the connect form suggests, and a token is sent over https
    alone: a save and the import refuse anything else, so no account's own
    address needs asking. WARN, never FAIL: a user can still connect at another
    address, and a public repository needs no account.

    A URL can carry userinfo, so it is redacted rather than printed raw.
    `load_config` refuses userinfo and an unparseable URL (ISSUE-620,
    `config.forge_url_errors`), so those arms are a backstop for a `Config`
    built without the loader.
    """
    name = "developer.forge_transport"
    dev, reason = _dev_gate(config)
    if dev is None:
        return CheckResult(name, SKIP, reason)

    plaintext, embedded = [], []
    for label in (f"{forge.name}_url" for forge in FORGES):
        url = getattr(dev, label)
        if not url:
            continue
        try:
            parts = urlsplit(url)
        except ValueError:
            # `http://[::1` raises Invalid IPv6 URL. Unguarded, `run_checks`
            # turns that into a FAIL that blames the check for the typo.
            embedded.append(f"{label} is not a parseable URL")
            continue
        if "@" in (parts.netloc or ""):
            embedded.append(f"{label} = {_redact_userinfo(url)}")
        elif parts.scheme == "http":
            plaintext.append(f"{label} = {_redact_userinfo(url)}")

    if not plaintext and not embedded:
        return CheckResult(name, OK, "the forge addresses in [developer] are https, as an account needs")

    details, remedies = [], []
    if embedded:
        details.append(f"a forge URL carries a credential or cannot be read: {', '.join(embedded)}")
        remedies.append(
            "Take the credential out of the URL and revoke it, since a URL reaches logs, "
            "remotes and process arguments. Each user connects an account in Settings > Connections."
        )
    if plaintext:
        details.append(
            f"no Git account can be connected at {', '.join(plaintext)}, since a token is only sent over https")
        remedies.append("Point the URL at https and restart. A user can also connect at another https address.")
    return CheckResult(name, WARN, "; ".join(details), remedy=" ".join(remedies))


# ---------------------------------------------------------------------------
# web.*
# ---------------------------------------------------------------------------

def check_basemap(config: "Config", probe: bool) -> CheckResult:
    """Whether the map surfaces have a background that will actually render.

    **This check deliberately opens no socket, and that is the finding rather
    than a shortcut.** Two facts, both established by measurement, remove the
    value a fetch would have had:

    The watermark is not observable from the response. Measured against the
    live service on 2026-08-28, CARTO returns 200, ``content-type: image/png``
    and a byte-identical body and ETag for a keyless request, a request with a
    bogus key and (by construction) a good one. There is no status, header or
    length to key on, so a probe there reports a working basemap for a defaced
    one — worse than not probing, because it manufactures confidence.

    And the daemon is the wrong host. Tiles are fetched by the *browser*, over
    a different route. A deployment whose egress is a proxy would fail a probe
    for a basemap every browser on the network renders correctly, and one with
    open egress would pass for a browser network that blocks the CDN. Running
    it anyway also put a third-party request on the daemon's boot path and on
    the hourly doctor sweep — up to two per run, at ``PROBE_TIMEOUT`` each,
    where a CDN blip becomes a FAIL and pages the operator about a deployment
    with nothing wrong with it.

    What is left is the half that *is* decidable from here, and it happens to
    be the half that matters: a keyed provider with no key is exactly the
    reported bug (ISSUE-334), and configuration says so for free and with
    certainty. ``probe`` is accepted to satisfy the ``Check`` protocol and is
    unused.
    """
    from istota.webui.map_basemap import resolve_basemap

    web = getattr(config, "web", None)
    if not web or not web.enabled:
        return CheckResult(
            "web.basemap", SKIP, "web interface disabled", scope=DEPLOYMENT
        )

    m = getattr(web, "map", None)
    if m is None:
        return CheckResult(
            "web.basemap", SKIP, "no [web.map] configuration", scope=DEPLOYMENT
        )

    spec = resolve_basemap(
        provider=m.provider,
        api_key=m.api_key,
        dark_style=m.dark_style,
        light_style=m.light_style,
        attribution=m.attribution,
    )

    if spec.needs_key:
        return CheckResult(
            "web.basemap",
            WARN,
            f"provider is {m.provider!r} with no API key, so its tiles come "
            "back watermarked 'API KEY REQUIRED' with a 200 status; the maps "
            f"are rendering on {spec.provider!r} instead",
            remedy=(
                "Request a free key at https://carto.com/basemaps/apikey/ and "
                "set it in [web.map] api_key, or per user on the location "
                "settings page. Or set [web.map] provider = \"openfreemap\", "
                "which needs no key. Note that CARTO is retiring its raster "
                "service, so a key buys time rather than a fix."
            ),
            scope=DEPLOYMENT,
        )

    if spec.fell_back:
        return CheckResult(
            "web.basemap",
            WARN,
            f"basemap config did not resolve as written: {spec.warning}",
            remedy=(
                "Fix [web.map] provider, or the custom style URLs beside it. "
                f"The maps are rendering on {spec.provider!r} meanwhile."
            ),
            scope=DEPLOYMENT,
        )

    detail = f"provider {spec.provider!r}"
    if spec.provider in _UNVERIFIABLE_KEY_PROVIDERS:
        detail += (
            " with an API key configured — configured, not verified: the "
            "service answers 200 with the same watermarked tile for a good "
            "key, a bad key and no key at all"
        )
    if spec.warning:
        detail += f"; {spec.warning}"
    return CheckResult("web.basemap", OK, detail, scope=DEPLOYMENT)


# Providers whose key cannot be validated from a response. Named here rather
# than imported so the reason travels with the sentence that depends on it.
_UNVERIFIABLE_KEY_PROVIDERS = frozenset({"carto"})


def check_avatar_import(config: "Config", probe: bool) -> CheckResult:
    """Whether Nextcloud profile pictures are being imported, and what happened.

    **This check opens no socket, and that is deliberate rather than lazy.**
    Doctor runs on the daemon's start-up path, on a scheduler interval, from
    `istota doctor` and from the admin dashboard's Health pane. A live Nextcloud
    call here would put a remote timeout in front of all four, and the Health
    pane is a page a person is waiting on. Same reasoning as `web.basemap`.

    So it reports configuration and recorded state: the two switches, the counts
    in `user_avatars`, and what the last tick wrote down. That last part is the
    only way to answer the question that actually matters here — whether
    Nextcloud sends the custom-avatar header at all. Without it nothing can ever
    be imported, and no count of stored rows distinguishes that from a
    deployment where nobody has set a Nextcloud avatar. `probe` is accepted to
    satisfy the `Check` protocol and is unused.
    """
    from istota import db
    from istota.webui import avatars
    from .nextcloud.avatars import CUSTOM_AVATAR_HEADER

    name = "web.avatar_import"

    web = getattr(config, "web", None)
    if not web or not web.enabled:
        return CheckResult(name, SKIP, "web interface disabled", scope=DEPLOYMENT)
    if not config.nextcloud_enabled:
        return CheckResult(
            name, SKIP,
            "no Nextcloud is configured; there is nothing to import from",
            scope=DEPLOYMENT,
        )
    if not getattr(web, "avatar_import_from_nextcloud", False):
        return CheckResult(
            name, SKIP, "[web] avatar_import_from_nextcloud is false",
            scope=DEPLOYMENT,
        )
    if not getattr(config.scheduler, "avatar_import_interval", 0):
        return CheckResult(
            name, SKIP, "[scheduler] avatar_import_interval is 0", scope=DEPLOYMENT,
        )

    try:
        with db.get_db(config.db_path) as conn:
            counts = avatars.import_counts(conn)
            state = avatars.read_import_state(conn)
    except Exception as exc:  # noqa: BLE001 - a check never raises
        return CheckResult(
            name, WARN, f"could not read the avatar tables: {exc}",
            remedy=(
                "Check `runtime.framework_db`, which reports on the database "
                "itself; this check reads it and nothing else."
            ),
            scope=DEPLOYMENT,
        )

    stored = (
        f"{counts['imported']} imported, "
        f"{counts['probes']} with no custom Nextcloud avatar"
    )

    if state is None:
        return CheckResult(
            name, OK,
            f"enabled every {config.scheduler.avatar_import_interval}s; "
            f"no import tick has been recorded yet; {stored}",
            scope=DEPLOYMENT,
        )

    header = state.get("header")
    ran = state.get("at") or "an unrecorded time"
    detail = (
        f"last tick at {ran} over {state.get('users', 0)} users "
        f"({state.get('imported', 0)} imported, "
        f"{state.get('no_custom', 0)} with no custom avatar, "
        # `unchanged` is the steady state — every user answering 304 — so
        # leaving it out made a healthy deployment print four zeroes that do
        # not add up to the user count beside them, which reads as a tick that
        # did nothing rather than one with nothing to do.
        f"{state.get('unchanged', 0)} unchanged, "
        f"{state.get('failed', 0)} failed); {stored}"
    )

    if header == avatars.HEADER_ABSENT:
        return CheckResult(
            name, WARN,
            f"{detail}; Nextcloud sent no {CUSTOM_AVATAR_HEADER} "
            "header, so a user-set picture cannot be told from the coloured "
            "letter it generates and nothing will be imported",
            remedy=(
                "Nothing here is broken and nothing is being imported. Either "
                "upgrade Nextcloud to a version that sends the header, or set "
                "[web] avatar_import_from_nextcloud = false to stop asking. "
                "Users can still upload their own picture in Settings."
            ),
            scope=DEPLOYMENT,
        )

    # **A tick every user failed is not an OK**, and it used to be: `failed` was
    # rendered into the detail and gated nothing, so the only non-OK this check
    # could produce was the absent header. A deployment whose every fetch raised
    # — a wrong `nextcloud.username`, an expired app password, a uid mapping
    # that matches no Nextcloud account — printed `5 failed` inside a green
    # line. The whole reason this row is written down is that doctor cannot open
    # a socket to find out; reading it and then ignoring the one column that
    # says "this is not working" gives that up for nothing.
    failed = state.get("failed", 0)
    progressed = state.get("imported", 0) + state.get("no_custom", 0)
    if failed and not progressed:
        return CheckResult(
            name, WARN,
            f"{detail}; every user the last tick tried failed",
            remedy=(
                "Check `nextcloud.username` and the app password, and that the "
                "ids in [users] are the Nextcloud uids. The daemon log carries "
                "the per-user reason at WARNING, tagged avatar_import_failed."
            ),
            scope=DEPLOYMENT,
        )

    # **A tick that has not run in days is not an OK either.** Two documented
    # paths stop this job silently and leave the last good row standing as the
    # current answer: `_spawn_background_check` will not start a second run
    # while the first is alive, so one wedged fetch means no further ticks
    # ever, and `check_avatar_import` returns early on an unreadable probe
    # state without recording anything at all.
    stale = _avatar_tick_is_stale(
        state.get("at"), config.scheduler.avatar_import_interval
    )
    if stale:
        return CheckResult(
            name, WARN,
            f"{detail}; that is more than {stale} — the import may have stopped",
            remedy=(
                "Check the daemon log for avatar-import errors. A tick that "
                "never finishes blocks every later one, since a second run is "
                "not started while the first thread is alive."
            ),
            scope=DEPLOYMENT,
        )

    if header == avatars.HEADER_UNOBSERVED:
        detail += "; nothing changed, so the custom-avatar header was not read"
    return CheckResult(name, OK, detail, scope=DEPLOYMENT)


def _avatar_tick_is_stale(at: object, interval: int) -> str | None:
    """How overdue the last tick is, or None if it is not.

    Returns a human phrase rather than a bool so the caller can say how late it
    is. Parses defensively and answers None on anything it cannot read: `at` is
    a JSON value out of a KV table, and a check never raises — reporting a
    healthy import as broken because a timestamp changed shape would be worse
    than the staleness it is looking for.
    """
    if not isinstance(at, str) or not at.strip() or interval <= 0:
        return None
    text = at.strip().replace("Z", "+00:00")
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    # Three intervals, not one: a tick runs on a cadence and a single missed
    # one is a restart or a slow fetch, not a fault worth paging about.
    limit = interval * 3
    age = (datetime.now(timezone.utc) - when).total_seconds()
    if age <= limit:
        return None
    return f"{limit // 3600}h" if limit >= 3600 else f"{limit}s"


def check_web_auth(config: "Config", probe: bool = True) -> list[CheckResult]:
    """Report login prerequisites without importing the web app or sending mail."""
    from istota import user_profiles
    from istota.webui import auth as web_auth
    from istota.webui import session_secret as web_session_secret
    from .config import is_loopback_hostname, loopback_address, normalize_auth_methods

    methods = config.web.auth
    source = "config/default"
    if normalize_auth_methods(os.environ.get("ISTOTA_WEB_AUTH", "")):
        source = "ISTOTA_WEB_AUTH override"
    results = [CheckResult(
        "web.auth.methods", OK if methods else FAIL,
        f"Enabled methods: {', '.join(methods) or '(empty)'}; source: {source}",
        "Set web.auth to nextcloud, email, or local-only none." if not methods else "",
    )]
    names = ("site_hostname", "mail", "identities", "admins", "proxy_ip", "session_secret")
    if not config.web.has_method("email"):
        return results + [CheckResult(f"web.auth.{name}", SKIP, "Email login is disabled") for name in names]

    hostname = config.site.link_hostname.strip()
    if not hostname:
        named = "site.hostname is empty; email links cannot be built"
    elif is_loopback_hostname(hostname):
        named = f"Links in mails use {loopback_address(hostname)}, which opens on this machine alone"
    else:
        named = f"Links in mails use {hostname}"
    results.append(CheckResult(
        "web.auth.site_hostname", OK if hostname else FAIL, named,
        "Set site.hostname to the public web hostname." if not hostname else "",
    ))
    from .db import database_present

    identities = None
    profiles = None
    try:
        if not database_present(config.db_path):
            raise FileNotFoundError(str(config.db_path))
        identities = web_auth.list_identities(config.db_path)
        profiles = user_profiles.list_profiles(config.db_path)
    except Exception:
        logger.debug("Cannot inspect web login identities", exc_info=True)
    passwordless = sum(not row.password_hash and not row.disabled for row in identities) if identities is not None else None
    results.append(CheckResult(
        "web.auth.mail", OK if config.email.enabled else WARN,
        ("Mail enabled (delivery not probed)" if config.email.enabled else "Mail disabled")
        + ("; auth_new_browser_code has no effect without mail"
           if config.web.auth_new_browser_code and not config.email.enabled else "")
        + f"; {passwordless if passwordless is not None else 'unknown number of'} enabled identities without passwords",
        "Enable email delivery for self-service reset links and sign-in codes; use istota auth sign-in-code <user> for operator recovery."
        if not config.email.enabled else "",
    ))
    if identities is None or profiles is None:
        for name in ("identities", "admins"):
            results.append(CheckResult(
                f"web.auth.{name}", FAIL, "Cannot read login identities or user profiles",
                "Initialize the framework database and check its permissions.",
            ))
    else:
        identity_ids = {row.user_id for row in identities}
        live_ids = set(profiles)
        missing = len(live_ids - identity_ids)
        orphaned = len(identity_ids - live_ids)
        disabled = sum(row.disabled for row in identities if row.user_id in live_ids)
        limited = (methods == ["email"] and (missing or disabled)) or (passwordless and not config.email.enabled) or orphaned
        results.append(CheckResult(
            "web.auth.identities", WARN if limited else OK,
            f"{len(live_ids & identity_ids)} profiles with identity; {missing} without identity; "
            f"{orphaned} orphan identities; {disabled} disabled; {passwordless} without passwords",
            "Use istota auth list to inspect logins; attach missing identities, repair orphans, or enable mail for passwordless users."
            if limited else "",
        ))
        unsafe_admins = len(identities) > 1 and not config.admin_users
        results.append(CheckResult(
            "web.auth.admins", FAIL if unsafe_admins else OK,
            "Multiple identities and an empty admin allowlist: no user is an admin"
            if unsafe_admins else "Admin allowlist names the administrators of multiple email identities",
            "Populate the admins file with explicit administrator user ids." if unsafe_admins else "",
        ))
    # A public hostname is evidence of the shipped proxy deployment, not proof
    # of a particular topology. Operators must choose the trusted hop count.
    inert_ip = hostname and config.web.trusted_proxy_hops == 0
    results.append(CheckResult(
        "web.auth.proxy_ip", WARN if inert_ip else OK,
        "Public hostname with zero trusted proxy hops: proxied requests use only the email verification budget"
        if inert_ip else "Proxy IP throttle configuration has no unresolved public-host warning",
        "Set web.trusted_proxy_hops only when the backend is reachable exclusively through those trusted proxies."
        + (" Leave out the front at the public name, which is counted by itself." if config.site.public_hostname else "")
        if inert_ip else "",
    ))
    secret = web_session_secret.resolve(config, os.environ)
    results.append(CheckResult(
        "web.auth.session_secret", OK if secret else FAIL,
        "Session signing secret resolves" if secret else "No session signing secret resolves",
        "Set web.session_secret_key or ISTOTA_WEB_SESSION_SECRET_KEY." if not secret else "",
    ))
    return results


#: Where `web.tls` makes its handshake: the stack's nginx, as the istota
#: container reaches it on the compose network.
TLS_CHECK_TARGET = ("nginx", 443)
#: Under this many days to expiry the certificate is a WARN: certbot renews at
#: thirty, so a certificate this close has missed at least two renewals.
TLS_EXPIRY_WARN_DAYS = 14


def _tls_check_context():
    """The system trust store, which is what a browser holds the name to."""
    import ssl

    return ssl.create_default_context()


def check_web_tls(config: "Config", probe: bool) -> CheckResult:
    """In `direct` ingress, whether nginx serves a certificate a client accepts.

    One TLS handshake to the stack's nginx with the public name as SNI, made
    from this container, which mounts no certificate and no key. The ingress
    mode and the name come from the stack's host.env (`INGRESS`, `DOMAIN`),
    falling back to `[site] hostname`. Before the first certificate nginx
    serves port 80 alone, so nothing listens on 443 and this FAILs naming the
    first issuance. Opens a socket, so it needs `probe`.
    """
    name = "web.tls"
    ingress = os.environ.get("INGRESS", "").strip()
    if ingress != "direct":
        return CheckResult(
            name, SKIP,
            f"INGRESS is {ingress or 'unset'}; this stack's nginx terminates no public TLS",
        )
    if not probe:
        return CheckResult(name, SKIP, "a TLS handshake needs probe")
    domain = (os.environ.get("DOMAIN", "") or config.site.hostname or "").strip()
    if not domain:
        return CheckResult(
            name, FAIL, "INGRESS=direct and neither DOMAIN nor [site] hostname names the stack",
            remedy="Re-run `istota setup` with --hostname, which writes both.",
        )
    import socket
    import ssl

    host, port = TLS_CHECK_TARGET
    try:
        with socket.create_connection((host, port), timeout=5) as raw:
            with _tls_check_context().wrap_socket(raw, server_hostname=domain) as tls:
                certificate = tls.getpeercert() or {}
                version = tls.version() or "unknown"
    except ssl.SSLCertVerificationError as exc:
        return CheckResult(
            name, FAIL,
            f"the certificate served for {domain} is not accepted: {exc.verify_message or exc.reason}",
            remedy=(
                "Check the certificate in /srv/app/istota/letsencrypt (acme) or "
                "/srv/app/istota/certs (files) is for this name, unexpired and complete "
                "(fullchain.pem), then `docker compose restart nginx`."
            ),
        )
    except (ConnectionRefusedError, socket.timeout, TimeoutError) as exc:
        return CheckResult(
            name, FAIL, f"nothing answers TLS on {host}:{port} ({exc.__class__.__name__})",
            remedy=(
                "nginx serves port 80 alone until a certificate exists. Run certbot "
                "once (`istota-stack setup` does), or put fullchain.pem and privkey.pem "
                "in /srv/app/istota/certs; the deploy hook restarts nginx onto port 443."
            ),
        )
    except (OSError, ssl.SSLError) as exc:
        return CheckResult(
            name, FAIL, f"the TLS handshake with {host}:{port} failed: {exc}",
            remedy="Read `docker compose logs nginx`; the istota-ingress lines say what it rendered.",
        )
    expires = certificate.get("notAfter")
    if not expires:
        return CheckResult(name, OK, f"{domain}: certificate accepted ({version})")
    days = int((ssl.cert_time_to_seconds(expires) - time.time()) // 86400)
    detail = f"{domain}: certificate accepted ({version}), {days} days to expiry"
    if days < TLS_EXPIRY_WARN_DAYS:
        return CheckResult(
            name, WARN, detail,
            remedy="Renewal is overdue: check `systemctl status istota-certbot.timer` on the VM.",
        )
    return CheckResult(name, OK, detail)


#: How long `web.public_address` waits for one read, and for the whole answer:
#: a socket timeout bounds neither the resolver nor a body sent byte by byte.
PUBLIC_ADDRESS_TIMEOUT = 8.0
PUBLIC_ADDRESS_DEADLINE = 15.0
PUBLIC_ADDRESS_MAX_BODY = 64 * 1024
#: The address the stack's tunnel container reaches nginx at, which is what the
#: published application in the Cloudflare dashboard must name.
TUNNEL_SERVICE_URL = "http://istota:8080"


def _fetch_public_state(url: str) -> tuple[int, bytes, dict[str, str]]:
    """GET ``url`` as a visitor would: the status, the start of the body, the headers.

    No redirect is followed and no proxy variable is read. Raises what stopped
    it, or TimeoutError past the deadline, leaving the thread to its socket.
    """
    from istota.lib import fixed_get
    from istota.webui.request_guards import DOCTOR_FORWARDED_FOR

    box: list = []

    def run() -> None:
        try:
            box.append(fixed_get.get(
                url, {"Accept": "application/json", "User-Agent": "istota-doctor",
                      "X-Forwarded-For": DOCTOR_FORWARDED_FOR},
                PUBLIC_ADDRESS_TIMEOUT, max_body=PUBLIC_ADDRESS_MAX_BODY,
            ))
        except Exception as exc:  # noqa: BLE001 - raised below, in the caller's thread
            box.append(exc)

    thread = threading.Thread(target=run, name="doctor-public-address", daemon=True)
    thread.start()
    thread.join(PUBLIC_ADDRESS_DEADLINE)
    if not box:
        raise TimeoutError("timed out")
    if isinstance(box[0], Exception):
        raise box[0]
    return box[0]


def own_front_service(config: "Config") -> str:
    """Where a front the person runs themselves must send requests: the port `local` ingress publishes."""
    from istota.setup_wizard import local_publish_port

    return f"http://127.0.0.1:{local_publish_port(config.site.hostname)}"


def check_public_address(config: "Config", probe: bool) -> CheckResult:
    """What a visitor to `[site] public_hostname` gets.

    Under `probe` it fetches the one route the web app answers without a
    session, and says what answered instead of istota. `code` is what
    `istota-stack public-address status` reads: empty when istota answered (or
    there is no public name, a SKIP), `not_checked` without a probe, and
    otherwise the finding. What comes and goes by itself (a tunnel
    reconnecting, a restart, no network) is a WARN, so a laptop waking up
    alerts nobody; what somebody has to correct is a FAIL.

    The request leaves from this install, not from the internet. It cannot see
    a front that is reachable from inside alone, and a home router that does
    not loop its own address back reads as refused or timed out.
    """
    name = "web.public_address"
    public = config.site.public_hostname
    if not public:
        return CheckResult(name, SKIP, "this install has no public name beside [site] hostname")
    address = f"https://{public}"
    if not probe:
        return CheckResult(name, OK, f"served at {address} (not fetched)", code="not_checked")

    def found(status: str, code: str, detail: str, remedy: str) -> CheckResult:
        return CheckResult(name, status, detail, remedy=remedy, code=code)

    try:
        http_status, body, headers = _fetch_public_state(f"{address}/istota/api/setup/state")
    except Exception as exc:  # noqa: BLE001 - a check never raises
        result = _public_address_unreachable(found, config, exc)
        elsewhere = result.code not in ("no_dns", "dns_failed")
    else:
        headers = {key.lower(): value for key, value in headers.items()}
        result = _public_address_answer(found, config, http_status, body, headers)
        # Only a tunnel's name has to lead to Cloudflare. A front of the person's
        # own may stand on this network, and what it answers is the finding.
        elsewhere = (
            result.status != OK and bool(config.site.tunnel) and not _from_cloudflare(headers)
            and result.code not in ("starting", "host_rewritten")
        )
    return (_public_address_elsewhere(found, public) if elsewhere else None) or result


def _from_cloudflare(headers: dict[str, str]) -> bool:
    return headers.get("server", "").lower() == "cloudflare" or "cf-ray" in headers


def _public_address_elsewhere(found, public: str) -> CheckResult | None:
    """The finding for a name this network's own DNS answers with a private address, or None."""
    from istota.sandbox import net_guard

    private = net_guard.first_non_public(net_guard.host_addresses(public, 443))
    if private is None:
        return None
    return found(
        WARN, "private_address",
        f"on this network {public} leads to {private}, a private address, so this check cannot see what visitors get",
        "Try it from a phone on mobile data. To use it on this network too, have your router or DNS server "
        "answer this name as public DNS does; a wildcard record for the domain is a common cause.",
    )


def _public_address_unreachable(found, config: "Config", exc: Exception) -> CheckResult:
    """The finding for a fetch that got no HTTP answer."""
    from istota.lib import unreachable

    public, tunnel = config.site.public_hostname, bool(config.site.tunnel)
    reason = unreachable.unreachable_reason(exc)
    if reason == "dns" and unreachable.dns_did_not_answer(exc):
        return found(
            WARN, "dns_failed", f"{public} could not be looked up from here",
            "Check that this machine is online, then check again.",
        )
    if reason == "dns":
        return found(
            FAIL, "no_dns", f"{public} has no DNS record",
            "Add a published application for this name to the tunnel in the Cloudflare dashboard, which "
            "makes the record." if tunnel else "Point a DNS record for this name at the proxy in front.",
        )
    if reason == "tls":
        return found(
            FAIL, "tls_failed", f"no secure connection to {public} could be made",
            "Check the certificate for this name."
            + (" Cloudflare's free certificate covers one level below the domain: istota.example.com, "
               "and not istota.home.example.com." if tunnel else ""),
        )
    looped = (
        "Check that the tunnel is running and that the domain is on Cloudflare."
        if tunnel else
        "Check that the proxy in front is running and reachable. Some home routers do not let a machine "
        "inside reach their own public address, so try it from another network too."
    )
    if reason == "refused":
        return found(WARN, "refused", f"{public} refused the connection", looped)
    if reason == "timeout":
        # Cloudflare itself always answers: what is slow is behind it.
        return found(WARN, "timed_out", f"{public} did not answer in time",
                     "Istota may be starting or busy. Try again in some minutes, then restart Istota." if tunnel else looped)
    return found(WARN, "unreachable", f"{public} could not be reached", looped)


def _public_address_answer(found, config: "Config", status: int, body: bytes, headers: dict[str, str]) -> CheckResult:
    """The finding for an HTTP answer. ``headers`` have lowercased names.

    Nothing the answer says is repeated, except a redirect's host where it is a
    plain DNS name: whoever answers here may be a stranger.
    """
    from istota.config import public_hostname_refusal
    from istota.webui.request_guards import HOST_REWRITTEN, UNKNOWN_HOST

    public, tunnel = config.site.public_hostname, bool(config.site.tunnel)
    cloudflare = _from_cloudflare(headers)
    renamed = False
    if status == 200:
        try:
            document = json.loads(body)
        except (ValueError, RecursionError):
            document = None
        if isinstance(document, dict) and document.get("phase") == "configured":
            # A web app from before `public_name` leaves it out.
            renamed = document.get("public_name") is False
            if not renamed and document.get("visitor") in ("unknown", "claimed"):
                return found(
                    WARN, "visitor_hidden",
                    f"https://{public} answers with Istota, and the proxy in front does not say who visits, so "
                    "the limit on sign-in attempts per address does not work",
                    "Have the proxy set X-Forwarded-For to the visitor's address, or add it at the end, and "
                    "not pass on only what the visitor sent.",
                )
            if not renamed:
                return found(OK, "", f"https://{public} answers with Istota", "")
    if renamed or status == 421 or (
        status == 403 and body.strip() in (HOST_REWRITTEN.encode(), UNKNOWN_HOST.encode())
    ):
        return found(
            FAIL, "host_rewritten", f"the proxy in front of {public} sends requests on under another name",
            "Pass the Host header on unchanged. In a Cloudflare tunnel, clear the published application's "
            "HTTP Host Header setting.",
        )
    if 300 <= status < 400:
        try:
            target = urlsplit(headers.get("location", "")).hostname or ""
        except ValueError:
            target = ""
        if target == "cloudflareaccess.com" or target.endswith(".cloudflareaccess.com"):
            return found(
                FAIL, "access", f"Cloudflare Access is in front of {public} and asks for its own sign-in",
                "Remove the Access application for this name. Apps, trackers and calendar feeds cannot "
                "pass it, and Istota has its own sign-in.",
            )
        where = f" to {target}" if target and public_hostname_refusal(target) is None else ""
        return found(
            FAIL, "redirected", f"{public} redirects{where} instead of answering",
            "Remove the redirect rule for this name from whatever is in front of Istota.",
        )
    if status == 503 and headers.get("x-istota-upstream") == "unavailable":
        return found(
            WARN, "starting", f"{public} reaches this install, whose web app is not answering yet",
            "It takes a few minutes after an update. If it stays, run `istota-stack status`.",
        )
    if status == 530 and cloudflare:
        return found(
            WARN, "tunnel_down", f"Cloudflare has {public} and no connected tunnel for it",
            "Check that the tunnel is running, and that its token is for the tunnel this name is "
            "published on." if tunnel else "Check that your cloudflared is running.",
        )
    if status in (502, 504) or (cloudflare and 520 <= status <= 527):
        service = TUNNEL_SERVICE_URL if tunnel else own_front_service(config)
        return found(
            FAIL, "service_unreachable", f"the front at {public} could not reach Istota (HTTP {status})",
            f"Set the published application's Service URL to {service} in the Cloudflare dashboard."
            if tunnel else f"Point the proxy in front at {service} on this machine.",
        )
    if status == 403 and cloudflare:
        return found(
            FAIL, "blocked", f"Cloudflare refused the request to {public}",
            "Look for an Access application, a WAF rule or a bot setting on this name in the Cloudflare "
            "dashboard.",
        )
    return found(
        FAIL, "not_istota", f"{public} answers, and not with Istota (HTTP {status})",
        f"Check that the name is published on this tunnel, with {TUNNEL_SERVICE_URL} as its Service URL and no path."
        if tunnel else
        f"Check that the DNS record leads to your proxy, and that the proxy sends this name to "
        f"{own_front_service(config)}.",
    )


_CONFIG_PENDING_STALE_SECONDS = 600
_CONFIG_TAKEN_STALE_SECONDS = 3600


def _seconds_since(stamp: object) -> float | None:
    try:
        at = datetime.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return (datetime.now(timezone.utc) - at).total_seconds()


def check_config_applier(config: "Config", probe: bool) -> CheckResult:
    """Whether the host applier is taking the web config editor's requests.

    From database state only: doctor runs in the daemon, which has neither the
    applier variable nor the requests bind the web container gets. A request
    still `pending` after ten minutes means neither the path unit nor its
    five-minute timer ran `istota-stack config-apply`; one `taken` or
    `building` for an hour means a run died before recording an outcome, which
    the next run marks failed. Reads only, so it is safe under `probe=False`.
    """
    import sqlite3

    name = "web.config_applier"
    db_path = Path(config.db_path)
    if not db_path.exists():
        return CheckResult(name, SKIP, f"{db_path} does not exist")
    try:
        conn = sqlite_util.connect_read_only(db_path)
    except sqlite3.Error as exc:
        return CheckResult(name, SKIP, f"{db_path} could not be opened: {exc}")
    try:
        total = conn.execute("SELECT COUNT(*) FROM config_change_requests").fetchone()[0]
        open_rows = conn.execute(
            "SELECT id, status, created_at, taken_at FROM config_change_requests "
            "WHERE status IN ('pending','taken','building')"
        ).fetchall()
    except sqlite3.Error as exc:
        return CheckResult(name, SKIP, f"the config request table could not be read: {exc}")
    finally:
        conn.close()
    if not total:
        return CheckResult(name, SKIP, "no configuration change has been requested from the web")
    for request_id, status, created_at, taken_at in open_rows:
        if status == "pending":
            age = _seconds_since(created_at)
            if age is not None and age > _CONFIG_PENDING_STALE_SECONDS:
                return CheckResult(
                    name, WARN,
                    f"config request {request_id} has waited {int(age // 60)} minutes for the host",
                    remedy=(
                        "On the host, check `systemctl status istota-config-apply.path "
                        "istota-config-apply.timer` and run `istota-stack config-apply`; "
                        "an admin can cancel the request from Admin → Configuration."
                    ),
                )
        else:
            age = _seconds_since(taken_at or created_at)
            if age is not None and age > _CONFIG_TAKEN_STALE_SECONDS:
                return CheckResult(
                    name, WARN,
                    f"config request {request_id} has been {status} for {int(age // 60)} minutes "
                    "with no outcome recorded",
                    remedy=(
                        "On the host, read `journalctl -u istota-config-apply.service`; the next "
                        "`istota-stack config-apply` run marks the request failed."
                    ),
                )
    return CheckResult(name, OK, f"{total} config request(s) on record, none stuck")


def check_web_static(config: "Config", probe: bool) -> CheckResult:
    """The SvelteKit build the web surface serves actually exists.

    A web-builder stage that silently produced nothing gives a running server
    that 404s its own app shell — which reads as a routing bug for as long as it
    takes someone to look in the image.
    """
    if not getattr(config.web, "enabled", False) and not getattr(config, "site", None):
        return CheckResult("web.static", SKIP, "no web surface configured", scope=IMAGE)
    if not getattr(config.web, "enabled", False):
        return CheckResult("web.static", SKIP, "[web] enabled = false", scope=IMAGE)
    # The leaf, not `web_app`: importing that module pulls in FastAPI, authlib,
    # starlette and httpx (+56 MB RSS, permanently, in the scheduler process)
    # and runs a second full `load_config()` at import time. A diagnostic does
    # not get to cost that.
    from istota.webui.static_dir import resolve_static_dir

    index = Path(resolve_static_dir()) / "index.html"
    if not index.is_file():
        return CheckResult(
            "web.static",
            FAIL,
            f"{index} does not exist",
            remedy="Build the frontend (`npm --prefix web run build`); the image's web-builder stage does this.",
            scope=IMAGE,
        )
    if index.stat().st_size == 0:
        return CheckResult(
            "web.static",
            FAIL,
            f"{index} is empty",
            remedy="Rebuild the frontend; the build produced a zero-byte app shell.",
            scope=IMAGE,
        )
    return CheckResult("web.static", OK, f"{index} is present ({index.stat().st_size} bytes)", scope=IMAGE)


_SHA_LENGTHS = (40, 64)


def _repo_root() -> Path:
    """The checkout this package was imported from, if it is one.

    The same derivation :func:`static_dir.resolve_static_dir` uses for its
    repo-relative candidate, so the two agree about which tree is in play.

    Two levels above the package directory. Under the Ansible deployment that
    is the checkout at ``istota_repo_dir``, since ``uv sync`` installs the
    project editable and ``__file__`` resolves into ``{repo}/src/istota/``. On
    a wheel install it is a directory inside the venv rather than
    site-packages, and either way it holds no ``.git`` — which is what makes
    the check below skip there instead of guessing.
    """
    return Path(__file__).resolve().parent.parent.parent


def _is_sha(value: str) -> bool:
    return len(value) in _SHA_LENGTHS and all(c in "0123456789abcdef" for c in value.lower())


def check_web_build_current(config: "Config", probe: bool) -> CheckResult:
    """The served bundle is current for the ``web/`` tree this checkout has.

    ``web.static`` asks only whether ``index.html`` exists and is non-empty,
    and both stay true across a stale bundle — which is the condition ISSUE-428
    reported: the auto-update cron shipped a frontend-only commit, restarted
    every unit, and the browser kept running old code with nothing on the host
    saying so. SvelteKit already emits ``_app/version.json`` for its own
    updated-build polling, and ``web/svelte.config.js`` stamps
    ``ISTOTA_BUILD_SHA`` into it, so the artifact names the commit it came from.

    **The question is whether ``web/`` moved, not whether HEAD did**, and the
    difference is the whole check. The cron rebuilds only when a commit touches
    ``web/``, by design, so on a busy branch the stamp trails HEAD almost all
    the time while the bundle is byte-for-byte the one this checkout would
    produce. Comparing the two shas for equality therefore reports a warning on
    an ordinary Python-only deploy — permanently, on a host whose cron fires
    every two minutes — and, worse, makes the genuinely stale bundle
    indistinguishable from the benign case the check exists to separate.

    That question needs git, so it is **probe-gated** and answers ``SKIP``
    without one. `probe` is True on every surface that matters — the boot run,
    the hourly sweep, ``istota doctor``, the admin pane — and False
    only on ``config.CONFIG_LOAD_CHECKS``, which this is not in.

    A mismatch is a **WARN**, and every state this cannot settle is a ``SKIP``.
    Three shipped shapes legitimately do not stamp a commit — a Docker image, a
    wheel install, a developer's own ``npm run build`` — and a check that cannot
    tell those from a stale deploy must not claim either. WARN rather than FAIL
    for the reason the severity exists: the next auto-update tick clears it, and
    a warning that pages someone is a failure wearing the wrong label.
    """
    if not getattr(config.web, "enabled", False):
        return CheckResult("web.build_current", SKIP, "[web] enabled = false")
    # Function-local like every other package import in this module: nothing
    # here may land on the config-load path's import graph.
    from istota.sandbox.git_hardening import GIT_HARDENING
    from istota.webui.static_dir import resolve_static_dir

    version_file = Path(resolve_static_dir()) / "_app" / "version.json"
    try:
        payload = json.loads(version_file.read_text(encoding="utf-8", errors="replace"))
        stamped = str(payload["version"])
    except (OSError, ValueError, KeyError, TypeError):
        return CheckResult(
            "web.build_current",
            SKIP,
            f"{version_file} is missing or unreadable",
        )
    if not _is_sha(stamped):
        return CheckResult(
            "web.build_current",
            SKIP,
            "the bundle is not stamped with a commit (an image, a wheel install "
            "or a local build)",
        )
    if not probe:
        return CheckResult(
            "web.build_current",
            SKIP,
            f"the bundle names {stamped[:12]}; comparing it to the checkout needs "
            "git, which was not executed",
        )
    root = _repo_root()
    if not (root / ".git").exists():
        return CheckResult(
            "web.build_current",
            SKIP,
            f"{root} is not a git checkout, so there is nothing to compare against",
        )
    # `stamped` is hex by `_is_sha` and this is an argv rather than a shell
    # string, so it can name no option and start no command. GIT_HARDENING for
    # the reason it always goes on a `git` call here: `diff.external` runs a
    # program named by the repository's own config.
    proc = _run(
        [
            "git",
            "-C",
            str(root),
            *GIT_HARDENING,
            "diff",
            "--quiet",
            stamped,
            "HEAD",
            "--",
            "web/",
        ]
    )
    if proc is None or proc.returncode not in (0, 1):
        # An unknown object is the ordinary case here, not a fault: the bundle
        # can outlive a re-clone or a history rewrite. Unanswerable, not stale.
        return CheckResult(
            "web.build_current",
            SKIP,
            f"git could not compare the bundle's commit {stamped[:12]} against the checkout",
        )
    if proc.returncode == 0:
        return CheckResult(
            "web.build_current",
            OK,
            f"the bundle was built from {stamped[:12]} and web/ has not changed since",
        )
    return CheckResult(
        "web.build_current",
        WARN,
        f"web/ has changed since the bundle was built from {stamped[:12]}",
        remedy=(
            "Rebuild the frontend from this checkout (`npm --prefix web run build` "
            "with ISTOTA_BUILD_SHA set to the commit), so the bundle and web/ agree."
        ),
    )


# ---------------------------------------------------------------------------
# sandbox.* (deep)
# ---------------------------------------------------------------------------


def check_sandbox_masks(config: "Config", probe: bool) -> CheckResult:
    """Spawn a real bubblewrap namespace and confirm the DB masks hold.

    The one check that costs a subprocess with a namespace in it, so it runs
    only under ``deep=True``. What it asserts is what argv assertions
    structurally cannot: that the database directories are empty and unwritable
    *inside* the namespace, rather than that the right flags were passed.

    **It probes under the NATIVE profile**, the only one: every brain's tools
    run in a NATIVE namespace, so this argv is the one a task builds
    (``tests/test_doctor.py::TestSandboxMasksUsesTheNativeProfile``). The
    CLAUDE profile, whose system-prompt bind could be shadowed by a config
    directory under ``db_path.parent``, went with the in-sandbox CLI.
    """
    if not probe:
        # The contract is unconditional: probe=False forbids spawning. Checked
        # before `_bwrap_usable()`, which spawns a probe of its own.
        return CheckResult(
            "sandbox.masks",
            SKIP,
            "a namespace cannot be entered without spawning one (probe disabled)",
        )
    if not getattr(config.security, "sandbox_enabled", False):
        # `_bwrap_usable()` answers "could a namespace be created", which is not
        # the same question. On a Linux host with bwrap installed and the
        # sandbox switched off, probing anyway would report a boundary healthy
        # that the executor never applies — the most misleading answer available.
        return CheckResult(
            "sandbox.masks",
            SKIP,
            "sandbox is disabled ([security] sandbox_enabled); the executor applies no masks",
        )
    if not _bwrap_usable():
        return CheckResult(
            "sandbox.masks", SKIP, "bubblewrap cannot create a namespace here"
        )
    try:
        import tempfile

        from . import db
        from .executor import SandboxProfile, build_bwrap_cmd

        # Both directories `build_bwrap_cmd` masks, not just the framework one —
        # the message says "directories" and `module_db_root()` is the one that
        # went unmasked in the first place.
        db_dirs = [Path(config.db_path).parent]
        try:
            db_dirs.append(config.module_db_root())
        except Exception:  # noqa: BLE001 - a misconfigured module_data_dir raises
            pass

        task = db.Task(
            id=0,
            status="running",
            source_type="doctor",
            user_id="doctor",
            prompt="",
        )
        # Two questions per directory: is it empty, and does a write into it
        # fail? A mask that is present but writable is the failure mode that
        # reads as corruption rather than as a boundary.
        probe_script = "; ".join(
            f'ls -A "{d}" 2>/dev/null | head -n 1; '
            f'touch "{d}/.doctor-probe" 2>/dev/null && echo WRITABLE'
            for d in db_dirs
        )
    except Exception as exc:  # noqa: BLE001 - a deep probe must not take the caller down
        return CheckResult(
            "sandbox.masks",
            FAIL,
            f"the sandbox probe could not be built: {exc}",
            remedy="Check [security] sandbox settings; build_bwrap_cmd refused to build a command.",
        )

    # A TemporaryDirectory, not a fixed path under temp_dir: the previous shape
    # created `{temp_dir}/doctor` on every deep run and never removed it.
    try:
        with tempfile.TemporaryDirectory(prefix="istota-doctor-") as user_temp:
            cmd = build_bwrap_cmd(
                ["/bin/sh", "-c", probe_script],
                config,
                task,
                developer=None,
                user_resources=[],
                user_temp_dir=Path(user_temp),
                # NATIVE, because this probe execs `/bin/sh` and not the
                # `claude` CLI — there is no reason for a diagnostic to build a
                # namespace holding the subscription credential. The masks it
                # asserts on are part of the generic plan and identical under
                # both profiles, so the verdict is unchanged.
                profile=SandboxProfile.NATIVE,
            )
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=DEEP_TIMEOUT, check=False
            )
    except subprocess.TimeoutExpired:
        return CheckResult(
            "sandbox.masks",
            FAIL,
            f"the sandbox probe timed out after {DEEP_TIMEOUT}s",
            remedy="Investigate by hand; a bubblewrap spawn that never returns is not a mask problem.",
        )
    except Exception as exc:  # noqa: BLE001 - a deep probe must not take the caller down
        return CheckResult(
            "sandbox.masks",
            FAIL,
            f"the sandbox probe could not be run: {exc}",
            remedy="Confirm bubblewrap works (`bwrap --version`).",
        )

    output = (result.stdout or "").strip()
    if "WRITABLE" in output:
        return CheckResult(
            "sandbox.masks",
            FAIL,
            "a database directory is writable inside the sandbox",
            remedy=(
                "build_bwrap_cmd must mask the DB directories last, read-only. A writable "
                "mask lets a sqlite3 probe create a zero-byte file that reads as corruption."
            ),
        )
    visible = [line for line in output.splitlines() if line and line != "WRITABLE"]
    if visible:
        return CheckResult(
            "sandbox.masks",
            FAIL,
            f"a database directory is not empty inside the sandbox ({len(visible)} entr(ies) visible)",
            remedy=(
                "Narrow [security] sandbox_ro_paths; an earlier bind is showing through "
                "the mask, or the mask is no longer the last mount operation."
            ),
        )
    return CheckResult(
        "sandbox.masks", OK, "the database directories are empty and unwritable inside the sandbox"
    )


def check_repos_layout(config: "Config", probe: bool) -> CheckResult:
    """Are this deployment's clones where the daemon now looks for them?

    ``developer.repos_dir`` became a *per-user* root: every consumer that scopes
    a task — the bwrap bind, the native brain's write root, the
    ``DEVELOPER_REPOS_DIR`` manifest variable, the credential scrub — takes
    ``{repos_dir}/{user_id}``. That applies whatever the container backend is,
    because it is what closes cross-user worktree access rather than anything to
    do with containers.

    **Which makes the upgrade a silent failure without this check.** On a host
    whose clones still sit flat under ``repos_dir``, the per-user directory is
    empty, the bind is skipped because its source does not exist, and the
    developer skill is unusable with no error anywhere naming a path. The
    Ansible role performs the move and refuses to guess an owner where there is
    more than one user; this is what says so on a host it did not reach — a
    manual install, a half-finished play, an operator who moved one user's
    clones and not another's.

    Cheap and I/O-only: two ``iterdir`` passes and a marker test per entry, no
    subprocess. That is a statement about the work, not about the import graph,
    and it is not the same thing as being safe on the config-load path — the
    ``from .executor import`` below pulls in most of the package. This check is
    deliberately outside ``config.CONFIG_LOAD_CHECKS`` for that reason.
    """
    name = "developer.repos_layout"
    dev, reason = _dev_gate(config)
    if dev is None:
        return CheckResult(name, SKIP, reason)

    root = Path(dev.repos_dir)
    if not root.is_dir():
        return CheckResult(
            name, SKIP, f"{root} does not exist yet, so there is nothing filed in it",
        )

    from .executor import get_user_repos_dir  # noqa: PLC0415 - executor pulls in most of the package

    users = set(getattr(config, "users", {}) or {})
    stray: list[str] = []
    try:
        entries = sorted(root.iterdir())
    except OSError as exc:
        return CheckResult(
            name, SKIP, f"{root} could not be listed: {exc}",
        )
    for entry in entries:
        if not entry.is_dir() or entry.is_symlink() or entry.name in users:
            continue
        if _holds_a_repository(entry):
            stray.append(entry.name)

    if not stray:
        expected = [u for u in sorted(users) if (root / u).is_dir()]
        return CheckResult(
            name, OK,
            f"{root} holds only per-user roots"
            + (f" ({', '.join(expected)})" if expected else " and is empty"),
        )

    example = get_user_repos_dir(config, sorted(users)[0]) if users else None
    return CheckResult(
        name, FAIL,
        f"{root} still holds repositories outside any user's directory: "
        f"{', '.join(stray[:5])}"
        + (f" and {len(stray) - 5} more" if len(stray) > 5 else ""),
        remedy=(
            "The daemon now looks under {repos_dir}/{user_id}"
            + (f" — for example {example} — " if example else " ")
            + "and binds nothing when that directory does not exist, so the "
            "developer skill cannot see these. Move them into the directory of "
            "the user they belong to; with a single admin, `python -m "
            "istota.maintenance.repos_relocate` moves them all to that admin."
        ),
    )


def _holds_a_repository(entry: "Path", depth: int = 0) -> bool:
    """Is there a git directory at or just below `entry`?

    Two levels, matching the documented layout (`<namespace>/<project>.git`) and
    the migration script's own scan. Bounded rather than a full walk, because
    this runs on the start-up path and `repos_dir` holds working trees.
    """
    markers = ("HEAD", "config", "objects")
    if all((entry / marker).exists() for marker in markers):
        return True
    if (entry / ".git").exists():
        return True
    if depth >= 2:
        return False
    try:
        children = sorted(entry.iterdir())
    except OSError:
        return False
    return any(
        child.is_dir() and not child.is_symlink()
        and _holds_a_repository(child, depth + 1)
        for child in children
    )


# ---------------------------------------------------------------------------
# The development container
# ---------------------------------------------------------------------------

#: The registry name. Four results hang off it, one per property.
CONTAINER_GROUP = "developer.container"

#: How long a transport probe waits on the socket. Shorter than `PROBE_TIMEOUT`
#: because there is a per-user loop behind it and a dead container should be
#: reported quickly rather than made to look like a hang.
CONTAINER_PROBE_TIMEOUT = 5.0

#: How long the *server* gives the one command this check runs (`test -d`).
#: A constant rather than the connect budget: they answer different questions,
#: and a command allowed exactly as long as the client will wait for a read is a
#: race the client loses about half the time.
CONTAINER_EXEC_TIMEOUT = 10.0


def _container_results(names: Iterable[str], status: str, detail: str, remedy: str = "") -> list[CheckResult]:
    """The same answer for several of the group's checks."""
    return [
        CheckResult(f"{CONTAINER_GROUP}.{name}", status, detail, remedy=remedy)
        for name in names
    ]


def _exec_transport_request(
    socket_path: "Path", payload: bytes, timeout: float
) -> tuple[list[dict], str]:
    """Send one request over the exec socket; return its control frames.

    Speaks the wire directly rather than shelling the client: the client's job
    is to be a shim's `exec` target and exit with a command's status, and doctor
    wants the control frames the server sent. `devbox_exec_protocol` is a
    stdlib-only leaf, so importing it here costs nothing.

    Returns ``(frames, "")`` or ``([], reason)``. Never raises — this is a
    start-up path.
    """
    import socket as socket_module  # noqa: PLC0415 - a leaf import on a probe path

    from istota.devbox import exec_protocol as proto  # noqa: PLC0415
    from istota.lib.unix_connect import connect_no_follow  # noqa: PLC0415

    sock = socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        try:
            connect_no_follow(sock, str(socket_path))
        except OSError as exc:
            return [], f"could not connect to {socket_path}: {exc}"

        try:
            sock.sendall(payload)
        except OSError as exc:
            return [], f"could not send to {socket_path}: {exc}"

        buffered = bytearray()

        def _recv_exactly(count: int) -> bytes | None:
            while len(buffered) < count:
                try:
                    chunk = sock.recv(65536)
                except OSError:
                    return None
                if not chunk:
                    return None
                buffered.extend(chunk)
            out = bytes(buffered[:count])
            del buffered[:count]
            return out

        # The acknowledgement line comes first, and an error one closes the
        # connection with nothing streamed behind it.
        line = bytearray()
        while b"\n" not in line:
            if buffered:
                line.extend(buffered)
                buffered.clear()
                continue
            try:
                chunk = sock.recv(65536)
            except OSError as exc:
                return [], f"no acknowledgement from {socket_path}: {exc}"
            if not chunk:
                return [], f"{socket_path} closed before acknowledging"
            line.extend(chunk)
        cut = line.index(b"\n")
        buffered[:0] = bytes(line[cut + 1 :])
        try:
            ack = proto.decode_ack(bytes(line[:cut]))
        except Exception as exc:  # noqa: BLE001 - a malformed ack is a finding
            return [], f"{socket_path} sent an unreadable acknowledgement: {exc}"
        if ack.get("status") != "ok":
            return [], (
                f"{socket_path} refused the request: "
                f"{ack.get('code', '?')} {ack.get('message', '')}".strip()
            )
        if not proto.supported_protocol(ack.get("protocol")):
            return [], (
                f"{socket_path} speaks protocol {ack.get('protocol')!r}; this "
                f"daemon speaks {proto.PROTOCOL_VERSION}"
            )

        frames: list[dict] = []
        while True:
            header = _recv_exactly(proto.FRAME_HEADER_BYTES)
            if header is None:
                return frames, f"{socket_path} closed before the terminal frame"
            try:
                stream, length = proto.unpack_header(header)
            except Exception as exc:  # noqa: BLE001
                return frames, f"{socket_path} sent an unreadable frame: {exc}"
            body = _recv_exactly(length) if length else b""
            if body is None:
                return frames, f"{socket_path} closed mid-frame"
            if stream != proto.STREAM_CONTROL:
                continue
            try:
                obj = proto.decode_control(body)
            except Exception as exc:  # noqa: BLE001
                return frames, f"{socket_path} sent an unreadable control frame: {exc}"
            frames.append(obj)
            if proto.is_terminal(obj):
                return frames, ""
    except Exception as exc:  # noqa: BLE001 - never raise from a check
        return [], f"{socket_path}: {type(exc).__name__}: {exc}"
    finally:
        try:
            sock.close()
        except OSError:
            pass


def check_developer_container(config: "Config", probe: bool) -> list[CheckResult]:
    """The five properties of the development container that fail silently.

    Every one of these is a thing an operator learns about from a task failing
    hours later, or — worse — never learns about at all:

    * **backend** — the rendered config and the running daemon disagree, so a
      deployment that was switched on is still building on the host. A unit test
      cannot tell an operator that the host in front of them is the one with the
      problem.
    * **transport** — nothing answers on the socket. This is what replaces the
      per-task setup ping: the same question, asked once by an operator instead
      of once per task by every task, including the tasks that will never run a
      build.
    * **identity** — the container's uid is not the daemon's, or the two sides
      spell the repos root differently. Untreated, that ends in worktrees that
      can never be reaped, and there is no error message anywhere that says so.
    * **uv_cache** — the derived package cache, ``{repos_dir}/{user_id}/
      .package-caches``, is not visible inside the container, so it is not
      covered by the repos mount and every ``uv sync`` pays a full copy instead
      of a hardlink. Merely slow is what nobody investigates.
    * **command_reaper** — the server is running without the child that kills
      its commands when it is killed rather than stopped. Every command is
      still reaped on its own exit path, so nothing fails; what accumulates is
      builds that outlived a server the container's OOM killer picked off, and
      the only place that was ever visible is here.

    Returns five results whatever happens, so a caller can assert on a name
    rather than on a count.
    """
    from . import config as config_module  # noqa: PLC0415 - a cycle at module scope

    names = ("backend", "transport", "identity", "uv_cache", "command_reaper")
    backend = config_module.container_backend(config)
    results = [_container_backend_result(config, backend, config_module)]

    dev = getattr(config, "developer", None)
    if backend != config_module.CONTAINER_BACKEND_DEVBOX:
        # There used to be a fourth pair here worth warning about — the devbox
        # skill offered while `[developer.container] backend = "none"` meant
        # every verb but `reset` refused. The key is retired and the backend is
        # derived from `[devbox] enabled`, so that state can no longer be
        # configured and the detail only has to name whichever input is off.
        if not getattr(dev, "enabled", False):
            why = "the developer skill is off"
        elif not getattr(dev, "repos_dir", ""):
            why = "developer.repos_dir is empty, so there is no containment root"
        else:
            why = "[devbox] enabled is false"
            if shutil.which("node") is None:
                why += (
                    ". There is no Node.js here, so a JavaScript project needs a "
                    "devbox, or INSTALL_NODE=1 in host.env and a rebuilt image"
                )
        return results + _container_results(
            names[1:], SKIP,
            f"development commands run on the host: {why}",
        )

    users = config_module.devbox_users(config)
    if not users:
        return results + _container_results(
            names[1:], SKIP, "[devbox] users names nobody, so there is no devbox to reach",
        )
    if not probe:
        return results + _container_results(
            names[1:], SKIP,
            "reaching the container means opening its socket (probe disabled)",
        )

    return results + _container_probe_results(config, config_module, users)


def _container_backend_result(config: "Config", backend: str, config_module) -> CheckResult:
    """Does the file on disk derive what the running process believes?

    The daemon holds the config it loaded at start-up. An operator who edited
    ``config.toml`` — or an Ansible run that rendered a new one — has changed
    nothing until the daemon restarts, and the symptom is a feature that was
    switched on and did not switch on.

    Since the ``backend`` key was retired this has to re-derive rather than read
    one value, from the same three inputs :func:`config.devbox_container_backend`
    uses. That is the point of doing it here rather than comparing the key: a
    check that reads a key nobody sets any more reports ``OK`` on every
    deployment forever.

    A file still carrying the retired key is reported whatever the derivation
    says, because it is the one case where an operator's stated intent and the
    running behaviour can differ without any drift being present.
    """
    name = f"{CONTAINER_GROUP}.backend"
    path = getattr(config, "config_path", None)
    if not path:
        return CheckResult(
            name, SKIP,
            f"this process built its config in memory, so there is no rendered "
            f"file to compare backend={backend!r} against",
        )
    import tomli  # noqa: PLC0415

    try:
        with open(path, "rb") as handle:
            data = tomli.load(handle)
    except (OSError, ValueError) as exc:
        return CheckResult(
            name, WARN,
            f"{path} could not be read, so backend={backend!r} could not be "
            f"checked against it: {exc}",
            remedy="Fix or re-render the config file the daemon was started with.",
        )

    developer = data.get("developer") or {}
    on_disk = (
        config_module.CONTAINER_BACKEND_DEVBOX
        if (
            developer.get("enabled", False)
            and str(developer.get("repos_dir", "") or "").strip()
            and (data.get("devbox") or {}).get("enabled", False)
        )
        else config_module.CONTAINER_BACKEND_NONE
    )

    retired = (developer.get("container") or {}).get("backend")

    # **Drift is asked first, and the retired key never suppresses it.** The
    # obvious order — report the stale key and return — makes this check dead
    # on exactly the hosts most likely to have one: `config.toml.j2` stopped
    # emitting the key, so an Ansible-managed host loses it on the next deploy,
    # while a hand-maintained `/etc/istota/config.toml` keeps it for ever. On
    # those, a WARN about a key would stand in for a FAIL about a daemon
    # running the wrong thing, permanently and silently, which is the failure
    # class this check exists for.
    if on_disk != backend:
        detail = (
            f"{path} derives backend={on_disk!r} and this process is running "
            f"backend={backend!r}"
        )
        remedy = (
            "Restart the daemon so it loads the rendered config. Until it does, "
            "development commands run wherever the *running* value says."
        )
        if retired is not None:
            detail += (
                f". The file also still sets [developer.container] "
                f"backend={retired!r}, which is retired and ignored — it is not "
                f"the cause of this drift and deleting it will not clear it"
            )
        return CheckResult(name, FAIL, detail, remedy=remedy)

    if retired is not None:
        return CheckResult(
            name, WARN,
            f"{path} still sets [developer.container] backend={retired!r}, which "
            f"is retired and ignored; this deployment derives backend="
            f"{on_disk!r} from [devbox] enabled",
            remedy=(
                "Delete the key. If it was set to 'none' to keep builds on the "
                "host, turn [devbox] enabled off instead — that is now the one "
                "switch, and leaving the stale key in place hides which of the "
                "two an operator meant."
            ),
        )

    return CheckResult(
        name, OK, f"{path} and this process agree: backend={backend!r}",
    )


def _container_probe_results(config: "Config", config_module, users: list[str]) -> list[CheckResult]:
    """Transport, identity and uv_cache, from one connection per user."""
    from istota.devbox import exec_protocol as proto  # noqa: PLC0415

    timeout = min(
        float(
            getattr(
                getattr(getattr(config, "developer", None), "container", None),
                "connect_timeout_seconds",
                CONTAINER_PROBE_TIMEOUT,
            )
            or CONTAINER_PROBE_TIMEOUT
        ),
        PROBE_TIMEOUT,
    )

    # Not `security.sandbox_cache_dir`. That key stopped being the cache root:
    # the cache is derived at `{repos_dir}/{user_id}/.package-caches`, and the
    # key is read only where `repos_dir` is unset. Asking after it here would
    # warn on exactly the deployments that are configured correctly, since the
    # Ansible default for it is blank.
    repos_root_cfg = getattr(getattr(config, "developer", None), "repos_dir", "")
    from .executor import SANDBOX_CACHE_ROOT_NAME  # noqa: PLC0415 - executor pulls in most of the package

    reachable: list[str] = []
    transport_bad: list[str] = []
    identity_bad: list[str] = []
    identity_ok: list[str] = []
    cache_bad: list[str] = []
    cache_ok: list[str] = []
    reaper_bad: list[str] = []
    reaper_ok: list[str] = []
    without_a_devbox = sorted(set(getattr(config, "users", {}) or {}) - set(users))

    for user_id in users:
        socket_path = config_module.exec_socket_path(config, user_id)
        if socket_path is None:
            transport_bad.append(f"{user_id}: no socket path could be composed")
            continue
        # Its own arm because the cause differs: the volume is not mounted, so
        # the devbox was listed and the stack not started with it since.
        if not socket_path.parent.is_dir():
            transport_bad.append(
                f"{user_id}: no socket directory at {socket_path.parent}"
            )
            continue
        frames, error = _exec_transport_request(
            socket_path, proto.encode_ping_request(), timeout
        )
        if error:
            transport_bad.append(f"{user_id}: {error}")
            continue
        if not any(frame.get("pong") is True for frame in frames):
            transport_bad.append(f"{user_id}: {socket_path} answered without a pong")
            continue
        reachable.append(user_id)

        frames, error = _exec_transport_request(
            socket_path, proto.encode_stat_request(), timeout
        )
        stat = next((f for f in frames if "uid" in f), None)
        if stat is None:
            identity_bad.append(
                f"{user_id}: {error or 'the server sent no stat reply'}"
            )
        else:
            findings = _identity_findings(config, config_module, user_id, stat)
            if findings:
                identity_bad.extend(findings)
            else:
                identity_ok.append(user_id)
            # A server too old to answer says nothing, which is not the same as
            # answering `false`. Only an explicit `false` is a finding here.
            if stat.get("reaper") is False:
                reaper_bad.append(user_id)
            elif stat.get("reaper") is True:
                reaper_ok.append(user_id)

        if not repos_root_cfg:
            continue
        cache_dir = Path(repos_root_cfg) / user_id / SANDBOX_CACHE_ROOT_NAME
        frames, error = _exec_transport_request(
            socket_path,
            # A *server-side* budget, deliberately not `timeout`. That one is
            # the connect budget, which `_parse_container_block` floors at 0.1 —
            # an operator who sets it small for fast failure would otherwise get
            # a 0.1s kill budget on `test -d` and be told their cache mount is
            # missing. The two numbers answer different questions and one of
            # them is not the operator's to set.
            proto.encode_exec_request(
                argv=["test", "-d", str(cache_dir)],
                cwd=None,
                stdin=False,
                timeout=CONTAINER_EXEC_TIMEOUT,
            ),
            timeout,
        )
        terminal = next((f for f in frames if proto.is_terminal(f)), None)
        if error and terminal is None:
            cache_bad.append(f"{user_id}: {error}")
        elif terminal is None or terminal.get("exit_code") != 0:
            cache_bad.append(f"{user_id}: {cache_dir} is not a directory in the container")
        else:
            cache_ok.append(user_id)

    unknown = sorted(set(users) - set(getattr(config, "users", {}) or {}))
    results = [_transport_result(reachable, transport_bad, without_a_devbox, unknown)]
    results.append(_identity_result(identity_ok, identity_bad, reachable))
    results.append(_uv_cache_result(repos_root_cfg, cache_ok, cache_bad, reachable))
    results.append(_reaper_result(reaper_ok, reaper_bad, reachable))
    return results


def _identity_findings(config: "Config", config_module, user_id: str, stat: dict) -> list[str]:
    """What the container disagrees with the daemon about, if anything."""
    findings: list[str] = []
    daemon_uid = os.getuid() if hasattr(os, "getuid") else None
    container_uid = stat.get("uid")
    if daemon_uid is not None and container_uid != daemon_uid:
        findings.append(
            f"{user_id}: the container's server runs as uid {container_uid} and "
            f"this daemon is uid {daemon_uid}"
        )
    from .executor import get_user_repos_dir  # noqa: PLC0415 - executor pulls in most of the package

    expected = get_user_repos_dir(config, user_id)
    reported = stat.get("repos_root")
    if expected is not None and reported != str(expected):
        findings.append(
            f"{user_id}: the container's repos root is {reported!r} and this "
            f"daemon's is {str(expected)!r}"
        )
    return findings


def _fleet_result(
    name: str,
    *,
    bad: list[str],
    bad_status: str,
    bad_detail: str,
    bad_remedy: str,
    skip: bool,
    skip_detail: str,
    ok_detail: str,
    joiner: str = "; ",
) -> CheckResult:
    """The three arms every per-user devbox result reduces to.

    Findings first, then the nothing-to-say arm, then the count. ``bad_status``
    is FAIL where the transport or the identity is wrong and WARN where the
    deployment works and is merely worse than it should be, which is why it is
    an argument here rather than a rule.

    A caller with a precondition of its own answers it *before* calling this,
    rather than folding it into ``skip``. Folding is safe only while
    ``_container_probe_results`` leaves ``bad`` empty in that state, which makes
    the precondition contingent on a caller it does not control — and the one
    caller that has a precondition keeps it because a future caller might not
    hold that invariant, so it has to still fire when one does not.
    """
    if bad:
        return CheckResult(
            name, bad_status, bad_detail + joiner.join(bad), remedy=bad_remedy
        )
    if skip:
        return CheckResult(name, SKIP, skip_detail)
    return CheckResult(name, OK, ok_detail)


def _transport_result(
    reachable: list[str], bad: list[str], without_a_devbox: list[str], unknown: list[str]
) -> CheckResult:
    detail = f"the exec transport answered a ping for {len(reachable)} devbox user(s)"
    if without_a_devbox:
        detail += f"; {len(without_a_devbox)} configured user(s) have no devbox"
    # Membership is an exact match, so a mistyped entry moves the user it meant
    # back to the sandbox with nothing else to say so.
    if unknown and not bad:
        return CheckResult(
            f"{CONTAINER_GROUP}.transport", WARN,
            f"[devbox] users names {', '.join(unknown)}, which is no configured user",
            remedy="Write each entry as the user's id, in the same case, or remove it.",
        )
    return _fleet_result(
        f"{CONTAINER_GROUP}.transport",
        bad=bad,
        bad_status=FAIL,
        bad_detail="the exec transport did not answer for ",
        bad_remedy=(
            "Check the devbox container is up and its exec server is running "
            "(`docker logs devbox-<user>`), that ISTOTA_EXEC_SOCKET and "
            "ISTOTA_EXEC_REPOS_ROOT are set on the service, and that the "
            "socket directory is mounted into it. A user added to [devbox] users "
            "has no socket directory until `istota-stack update` has run."
        ),
        skip=not reachable,
        skip_detail="no devbox was asked",
        ok_detail=detail,
    )


def _identity_result(ok: list[str], bad: list[str], reachable: list[str]) -> CheckResult:
    return _fleet_result(
        f"{CONTAINER_GROUP}.identity",
        bad=bad,
        bad_status=FAIL,
        bad_detail="the daemon and the container do not agree: ",
        bad_remedy=(
            "Rebuild the devbox image with DEV_UID/DEV_GID set to the "
            "daemon's own uid and gid, and recreate the container. Until "
            "they match, every worktree that runs a build becomes "
            "unreapable and nothing else reports it."
        ),
        skip=not reachable,
        skip_detail="no container answered, so nothing was compared",
        ok_detail=f"uid and repos root agree for {len(ok)} devbox user(s)",
    )


def _reaper_result(
    ok: list[str], bad: list[str], reachable: list[str]
) -> CheckResult:
    """Is anything behind the exec server if it is killed rather than stopped?

    WARN rather than FAIL: the transport works, commands run, and every one of
    them is still killed on its own exit path. What is missing is the backstop
    for the one death that skips those paths — so the cost is builds that
    outlive a server the container's OOM killer picked off, which is a leak
    rather than an outage.

    A server too old to report the field is not a finding. It reports SKIP by
    landing in neither list, the same way an unreachable one does.
    """
    return _fleet_result(
        f"{CONTAINER_GROUP}.command_reaper",
        bad=bad,
        bad_status=WARN,
        bad_detail="the exec server has no command reaper for ",
        bad_remedy=(
            "Grep the container's log for 'reaper' (`docker logs "
            "devbox-<user>`) and restart the container. It either never "
            "started ('cannot start the reaper', 'cannot create the reaper "
            "pipe') or died later ('the reaper is gone', 'the reaper "
            "exited'), and the second is the common one. Until it is back, "
            "a server killed rather than stopped leaves every command it "
            "was running alive in the container."
        ),
        # Not `not reachable`: a reachable server too old to report the field
        # lands in neither list, and that is a SKIP too — with its own wording,
        # because "nothing answered" and "nothing was asked" send an operator
        # to different places.
        skip=not ok,
        skip_detail=(
            "no container reported whether it has a command reaper"
            if reachable
            else "no container answered, so nothing was asked"
        ),
        ok_detail=f"the command reaper is running for {len(ok)} devbox user(s)",
        joiner=", ",
    )


def _uv_cache_result(
    repos_root_cfg: str, ok: list[str], bad: list[str], reachable: list[str]
) -> CheckResult:
    """Is the derived package cache visible inside the container?

    The question this asks changed, and the old one would now be actively
    misleading. It used to be "did the operator set `security.sandbox_cache_dir`
    and is its bind present" — but the cache is derived at
    `{repos_dir}/{user_id}/.package-caches` now, that key is read only where
    `repos_dir` is unset, and its Ansible default is blank. Asking after the key
    would WARN on every correctly configured deployment.

    What is worth checking is the property, not the setting: the cache lives
    inside the repos subtree the container already mounts, so one mount covers
    cache and venv and `link(2)` hardlinks rather than copying. If that
    directory is missing from the container, the mount is wrong in a way that is
    slow rather than broken — which is exactly the failure nobody investigates
    on their own.
    """
    name = f"{CONTAINER_GROUP}.uv_cache"
    # Its own arm rather than an argument to the reducer, which checks findings
    # first: this precondition fires while a container is answering perfectly
    # well, and folding it in would make it contingent on the caller leaving
    # `bad` empty — true of `_container_probe_results` today and not a property
    # this reducer controls. Unreachable from `check_developer_container` as it
    # stands, since `devbox_container_backend` has `repos_dir` in its
    # conjunction and an empty one derives `backend = none`, so the outer gate
    # answers before a socket is opened. Kept because this is a private reducer
    # whose caller could relax, and pinned by a direct call in the doctor suite
    # — the existing check-level test for it passes through that outer gate.
    if not repos_root_cfg:
        return CheckResult(
            name, SKIP,
            "developer.repos_dir is unset, so there is no per-user repos subtree "
            "and no derived package cache to look for",
        )
    return _fleet_result(
        name,
        bad=bad,
        bad_status=WARN,
        bad_detail="the derived package cache is not visible in the container for ",
        bad_remedy=(
            "The cache is {developer.repos_dir}/{user}/.package-caches and "
            "sits inside the repos bind, so a missing directory means that "
            "bind is wrong or the container predates it. Check the mounts "
            "`istota devbox compose-file` renders and recreate the devbox "
            "container. Slow rather than broken — uv falls back "
            "to copying every wheel — which is why nothing else will tell you."
        ),
        skip=not reachable,
        skip_detail="no container answered, so nothing was checked",
        ok_detail=f"the derived package cache is visible for {len(ok)} devbox user(s)",
    )


# ---------------------------------------------------------------------------
# Devbox network isolation
# ---------------------------------------------------------------------------

#: What a devbox must not reach, asked from inside it on the stack: cloud
#: metadata and one RFC 1918 address. The VM's DOCKER-USER rules drop both.
DEVBOX_EGRESS_TARGETS: tuple[tuple[str, int], ...] = (
    ("169.254.169.254", 80),
    ("10.0.0.1", 80),
)
DEVBOX_EGRESS_CONNECT_SECONDS = 3


def _devbox_egress_probe(config: "Config", users: list[str], probe: bool) -> CheckResult:
    """What ``security.devbox_netfilter`` runs: connect from inside each devbox.

    The daemon runs in a container with no view of the VM's DOCKER-USER chain,
    so it cannot read the rules. It asks each devbox, through the exec
    transport, to open a TCP connection to each of ``DEVBOX_EGRESS_TARGETS``;
    a connection that opens is a FAIL. One that does not is an OK that cannot
    tell a dropped packet from an address with nothing behind it: the vm tier's
    row 10 witness supplies a target that answers, which this cannot.
    """
    name = "security.devbox_netfilter"
    if not probe:
        return CheckResult(
            name, SKIP,
            "asking the devboxes to connect out needs the exec transport (probe disabled)",
        )
    from istota import config as config_module  # noqa: PLC0415
    from istota.devbox import exec_protocol as proto  # noqa: PLC0415

    reached: list[str] = []
    unasked: list[str] = []
    for user_id in users:
        socket_path = config_module.exec_socket_path(config, user_id)
        if socket_path is None:
            unasked.append(f"{user_id}: no exec socket path")
            continue
        for host, port in DEVBOX_EGRESS_TARGETS:
            request = proto.encode_exec_request(
                argv=["timeout", str(DEVBOX_EGRESS_CONNECT_SECONDS), "bash", "-c",
                      f"exec 3<>/dev/tcp/{host}/{port}"],
                cwd=None, stdin=False, timeout=CONTAINER_EXEC_TIMEOUT,
            )
            frames, error = _exec_transport_request(
                socket_path, request, float(DEVBOX_EGRESS_CONNECT_SECONDS + 5),
            )
            terminal = next((f for f in frames if proto.is_terminal(f)), None)
            if terminal is None:
                unasked.append(f"{user_id}: {error or 'no exit status'}")
                break
            if terminal.get("exit_code") == 0:
                reached.append(f"{user_id} reached {host}:{port}")
    if reached:
        return CheckResult(
            name, FAIL,
            "a devbox opened a connection it must not: " + "; ".join(reached),
            remedy=(
                "On the VM: `systemctl restart istota-devbox-egress`, and check that "
                "ISTOTA_DEVBOX_SUBNET in /srv/app/istota/host.env is [devbox] network_subnet."
            ),
        )
    if unasked:
        return CheckResult(
            name, WARN,
            "the egress probe could not run in every devbox: " + "; ".join(unasked),
            remedy="Check `istota-skill devbox status` for each user, then re-run doctor.",
        )
    targets = ", ".join(f"{host}:{port}" for host, port in DEVBOX_EGRESS_TARGETS)
    return CheckResult(
        name, OK,
        f"no devbox ({len(users)}) could connect to {targets}",
    )


def check_devbox_netfilter(config: "Config", probe: bool) -> CheckResult:
    """Whether a devbox can reach what the VM's egress rules drop.

    The rules live in the VM's ``DOCKER-USER`` chain (``host/istota-devbox-egress.sh``),
    which the daemon's container cannot read, so the check asks each devbox in
    ``[devbox] users`` to connect out instead (``_devbox_egress_probe``). The
    vm tier's row 10 witness is the one that runs it against a target that
    answers.
    """
    name = "security.devbox_netfilter"
    devbox_on = getattr(getattr(config, "devbox", None), "enabled", False)
    if not devbox_on:
        return CheckResult(name, SKIP, "devbox is disabled ([devbox] enabled)")
    from .config import devbox_users  # noqa: PLC0415 - a cycle at module scope

    users = devbox_users(config)
    if not users:
        return CheckResult(
            name, SKIP,
            "no devbox users are configured ([devbox] users), so there is no devbox to ask",
        )
    return _devbox_egress_probe(config, users, probe)


# ---------------------------------------------------------------------------
# Per-skill user overlays
# ---------------------------------------------------------------------------

#: How many offending files the detail names before it stops. A check's detail
#: is one line, and a tree with fifty broken overlays is one problem to go and
#: look at rather than fifty to read here.
_OVERLAY_REPORT_LIMIT = 5

#: How much of one filename the detail carries. A filename here is text the
#: *model* wrote — the directory is bound read-write into that user's sandbox —
#: and a name may be 255 bytes of anything but ``/`` and NUL. The detail is
#: printed to a terminal and rendered into the admin dashboard, so the count
#: limit above bounds the wrong axis on its own.
_OVERLAY_NAME_CHARS = 64

#: Why an overlay will never be loaded, as opposed to loading with something
#: worth saying about it. A denylisted name and a body past the cap are each a
#: misfiling that reaches no prompt, that nothing else would ever mention, and
#: that a person fixes by renaming, shrinking or removing the file.
#:
#: ``unknown_skill`` is deliberately **not** here, and is decided per file by
#: ``_overlay_near_miss`` instead. It is the one reason an ordinary task can
#: produce with a single ``touch``, because the directory is inside the tree
#: ``build_bwrap_cmd`` binds read-write into that user's sandbox — so a flat
#: FAIL on it is a deployment-scope alert any task can pin red and an operator
#: learns to skip past, which costs the signal the check was built to give
#: (ISSUE-340). A name one or two edits from a real skill is still FAIL, because
#: that is a typo and a typo is the case the check exists for.
_OVERLAY_FATAL_REASONS = frozenset({"denylisted", "over_cap"})

#: Reported against a user's overlay *directory* rather than against a file in
#: it: the directory resolves inside that user's own tree, so
#: `contained_overlay_dir` accepts it, but a component of the path is a symlink
#: and `open_overlay_dir` refuses to follow one (ISSUE-344). Every reader takes
#: the strict answer, so none of that user's overlays reaches a prompt. Not in
#: `_OVERLAY_FATAL_REASONS`, which is matched against an `inspect_overlay`
#: reason and never sees this one — it is appended to `dir_findings` directly,
#: which reports at WARN rather than FAIL (a task can produce one at will).
#: Names what was established rather than a cause: `open_overlay_dir` collapses
#: every `OSError` to a refusal, so an unreadable `config`, a regular file at
#: `skills` and an I/O error on the mount all arrive here too.
_OVERLAY_DIR_UNOPENABLE = "dir_not_openable"

#: The other directory-level refusal, from `contained_overlay_dir` rather than
#: from the descriptor walk: the path resolves *outside* the user's own tree.
#: Reported rather than skipped, because nothing else looks at this directory —
#: the loader degrades to no overlay, and the read verbs only ever run for one
#: user who asked. Skipping it left the most clear-cut plant of the set as the
#: only one nothing anywhere reported.
_OVERLAY_DIR_OUTSIDE_TREE = "dir_outside_user_tree"

#: Edits allowed between a filename and a real skill name before the two stop
#: being a plausible typo of each other, keyed on whether the *filename* is
#: short. Two edits out of four characters is most of the name, so at that
#: length the budget is what turns every scratch file into an alert; the same
#: two out of nine is a slip.
#: `_loader.OVERLAY_UNKNOWN_SKILL`, restated so the label helpers need no
#: import of a module whose graph is heavy; the two are pinned equal by
#: `tests/test_doctor.py`.
_UNKNOWN = "unknown_skill"

_OVERLAY_TYPO_SHORT_NAME_CHARS = 5
_OVERLAY_TYPO_BUDGET_SHORT = 1
_OVERLAY_TYPO_BUDGET_LONG = 2


#: How much of the *note* half of a label the detail carries. Larger than the
#: filename budget because the two are sized for different things: 64 is sized
#: against a 255-byte filename, while a note is a fixed sentence plus a skill
#: name, and cutting at 64 took the name off ``did you mean
#: a_very_long_operator_defined_skill...`` — marked as truncated, but no longer
#: something an operator can copy.
_OVERLAY_NOTE_CHARS = 120


def _overlay_safe_text(text: str, limit: int = _OVERLAY_NAME_CHARS) -> str:
    """One field of a reportable label, with the control characters taken out.

    A newline would forge a second line in a one-line detail, and an ANSI
    escape would repaint an operator's terminal. Neither is hypothetical: a
    filename is chosen by whatever wrote the file, and that is a sandboxed task
    as often as it is a person. The note is held to the same rule because it
    now carries a skill name read off disk rather than only literals, and so is
    the user id, which is a directory name read off the same mount.
    """
    safe = "".join(ch if ch.isprintable() else "?" for ch in text)
    if len(safe) > limit:
        safe = safe[:limit] + "..."
    return safe


def _overlay_label(user_id: str, name: str, note: str) -> str:
    """One reportable filename and what is wrong with it, every field sanitized."""
    return (
        f"{_overlay_safe_text(user_id)}/{_overlay_safe_text(name)}"
        f" ({_overlay_safe_text(note, _OVERLAY_NOTE_CHARS)})"
    )


def _edit_distance(a: str, b: str, budget: int) -> int | None:
    """Levenshtein distance between ``a`` and ``b``, or None if it exceeds ``budget``.

    Bounded rather than exact because the only question asked of it is "within
    ``budget``?", and the bound is what keeps a directory of long junk names
    from costing a full matrix each. Two rows, and the row minimum is a lower
    bound on every distance reachable from it, so a row that is already over
    budget can stop.
    """
    if abs(len(a) - len(b)) > budget:
        return None
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        current = [i]
        for j, cb in enumerate(b, start=1):
            current.append(
                min(
                    previous[j] + 1,
                    current[j - 1] + 1,
                    previous[j - 1] + (0 if ca == cb else 1),
                )
            )
        if min(current) > budget:
            return None
        previous = current
    return previous[-1] if previous[-1] <= budget else None


#: A suffix that marks a file as *derived from* another rather than named for a
#: skill: an editor backup, a numbered copy, a hand-made snapshot. Matched only
#: against what is left when it is stripped, and only when that remainder is an
#: exact skill name — so this reads ``notes~``, ``notes2`` and ``notes.bak`` as
#: copies of the ``notes`` overlay and leaves every other name to the distance
#: test. Without it those are all one or two edits from a real name and so all
#: FAIL, which is the largest hole in ISSUE-340's fix: ``<skill>2``,
#: ``<skill>-1`` and ``<skill>~`` are exactly what a task leaves behind, and a
#: person who copies an overlay has not misspelled anything. The ``v`` of a
#: version marker is only recognised after a separator: without that, ``kv2``
#: strips to ``k`` and the ``kv`` skill behind it is never seen.
_OVERLAY_DERIVED_SUFFIX_RE = re.compile(
    r"(?:~|[ _.\-]?(?:copy|backup|bak|tmp|temp|orig|old|new|save)"
    r"|[ _.\-]v\d+|[ _.\-]?\d+)$",
    re.IGNORECASE,
)

#: How many stacked suffixes to strip — ``notes.bak2`` is two. Bounded because
#: the stem is a model-chosen filename and the loop is over its own output.
_OVERLAY_MAX_DERIVED_SUFFIXES = 3


def _derived_copy_of(stem: str, known_skills: Collection[str]) -> str | None:
    """The skill ``stem`` is a copy of, or None when it is not a copy of one.

    Returns the name rather than a bool so the report can say *which* file it
    was copied from: an operator reading ``unknown_skill`` against ``notes2.md``
    is otherwise told, by the WARN remedy, that the name is "not close enough
    to a skill to be a typo" — which is arithmetically false, since it is one
    edit away. It is here because it is a copy, and the label now says so.


    ``notes.bak`` is not a misspelling of ``notes``; it is a copy of it, and
    whoever made it did not believe it was live. The distance test cannot tell
    the two apart — a suffix is one or two edits either way — so this runs
    first and takes the FAIL back to a WARN. The file is still reported: what
    changes is which status it holds.

    Only an *exact* remainder counts. ``develper2`` strips to ``develper``,
    which is not a skill, so it falls through and is reported as the typo it
    is.
    """
    remaining = stem
    for _ in range(_OVERLAY_MAX_DERIVED_SUFFIXES):
        match = _OVERLAY_DERIVED_SUFFIX_RE.search(remaining)
        if match is None or match.start() == 0:
            return None
        remaining = remaining[: match.start()]
        if remaining in known_skills:
            return remaining
    return None


#: Split a filename into the words a person would read in it. A skill whose
#: every word appears is *named* by that filename even when the edit distance
#: is large, which is the direction distance is blind in: the more deliberately
#: someone decorates a name — ``developer.local``, ``01-developer``,
#: ``developer-overlay`` — the further it gets from ``developer`` and the
#: quieter a distance-only rule becomes, while the author's belief that the
#: file was live only gets more obvious.
_OVERLAY_TOKEN_SPLIT_RE = re.compile(r"[^0-9A-Za-z]+")

#: Below this a skill name is too short to carry meaning as a token — ``kv``
#: would match any filename with a ``kv`` word in it.
_OVERLAY_MIN_TOKEN_CHARS = 4


def _overlay_denylist() -> frozenset[str]:
    from .skills._loader import OVERLAY_DENYLIST  # noqa: PLC0415 - off the config-load path

    return OVERLAY_DENYLIST


def _denylist_key(name: str) -> str:
    from .skills._loader import _denylist_key as key  # noqa: PLC0415 - off the config-load path

    return key(name)


def _names_a_skill(stem: str, known_skills: Collection[str]) -> str | None:
    """The skill ``stem`` names outright, or None.

    Every word of the skill has to appear as a word of the filename, so
    ``developer.local`` and ``01-developer`` name ``developer`` while
    ``develop`` does not name anything. The longest match wins, so
    ``sensitive_actions_old`` reports the two-word skill rather than a
    one-word skill that happens to share a token.

    The false positive is real and accepted: ``release-notes.md`` names
    ``notes`` and will FAIL. It is also a file sitting in the overlay directory
    that reaches no prompt, so the report is not wrong about it — only louder
    than that particular name deserves.
    """
    tokens = {t.casefold() for t in _OVERLAY_TOKEN_SPLIT_RE.split(stem) if t}
    if not tokens:
        return None
    best: str | None = None
    for skill in sorted(known_skills):
        if len(skill) < _OVERLAY_MIN_TOKEN_CHARS:
            continue
        words = [w for w in _OVERLAY_TOKEN_SPLIT_RE.split(skill) if w]
        if words and all(w.casefold() in tokens for w in words):
            if best is None or len(skill) > len(best):
                best = skill
    return best


def _classify_unknown_overlay(
    stem: str, known_skills: Collection[str]
) -> tuple[bool, str]:
    """``(fails, note)`` for a filename that is not a known skill name.

    One place, because the severity and the words shown to the operator have to
    agree: every earlier version of this had a label that stated a reason the
    branch above it had not actually used.
    """
    copy_of = _derived_copy_of(stem, known_skills)
    if copy_of is not None:
        return False, f"{_UNKNOWN}, a copy of {copy_of}.md"
    near = _overlay_near_miss(stem, known_skills)
    if near is not None:
        if _denylist_key(near) in _overlay_denylist():
            # Suggesting a rename here would walk the operator straight into
            # the next FAIL: that name takes no overlay, and the write path
            # refuses it too.
            return True, f"{_UNKNOWN}, closest is {near}, which takes no overlay"
        return True, f"{_UNKNOWN}, did you mean {near}?"
    named = _names_a_skill(stem, known_skills)
    if named is not None:
        return True, f"{_UNKNOWN}, names the {named} skill but is not {named}.md"
    return False, _UNKNOWN


def _overlay_near_miss(stem: str, known_skills: Collection[str]) -> str | None:
    """The skill ``stem`` was probably meant to be, or None if nothing was.

    This is the whole of what separates ``develper.md`` — a customization its
    author believes is live and that nothing but ``doctor`` would ever mention
    — from ``zzz.md``, which is a scratch file. The first is worth a FAIL and
    the second is not.

    A dropped plural is on the FAIL side by design: ``note.md`` for the
    ``notes`` skill, ``task.md`` for ``tasks``. Those read as scratch names,
    and they are also the most common way there is to misspell a skill — a
    file whose rules reach no prompt either way. ``_derived_copy_of`` carves
    off the class that is genuinely not a misspelling.

    Compared case-insensitively, because ``Developer.md`` is a misfiling by the
    same argument. The whole index is compared against,
    denylisted names included: a misspelling of ``sensitive_actions`` is still
    a file somebody wrote rules into believing they would load.

    Ties are broken by name so two runs over the same directory report the
    same suggestion. ``known_skills`` is the ``load_skill_index`` mapping, whose
    order is the order three discovery layers happened to produce, so iterating
    it is deterministic within a process and not across deployments — which is
    the same problem as an unordered set for anything an operator compares.

    A candidate is skipped only on an **exact** string match, not on a
    casefolded distance of zero: ``Developer.md`` folds onto ``developer`` at
    distance zero and is precisely the misfiling worth reporting, since the
    index that rejected it is case-sensitive. An exact match means the caller
    is asking about a name the index never rejected, which is not a typo of
    anything.
    """
    if not stem:
        return None
    budget = (
        _OVERLAY_TYPO_BUDGET_SHORT
        if len(stem) < _OVERLAY_TYPO_SHORT_NAME_CHARS
        else _OVERLAY_TYPO_BUDGET_LONG
    )
    lowered = stem.casefold()
    best: tuple[int, str] | None = None
    for name in sorted(known_skills):
        if name == stem:
            continue
        distance = _edit_distance(lowered, name.casefold(), budget)
        if distance is None:
            continue
        if best is None or distance < best[0]:
            best = (distance, name)
    return None if best is None else best[1]


def _overlay_dirs(mount: Path, bot_dir: str) -> list[tuple[str, Path, Path | None]]:
    """`(user_id, user dir, overlay dir)` for every user under the mount with one.

    A `None` overlay dir means the path resolved outside that user's own tree —
    reported by the caller rather than dropped, since nothing else looks at it.

    Walked rather than taken from ``config.users`` because a user whose config
    block was removed still has a tree on disk, and a file left there is exactly
    the kind of thing nobody would otherwise be told about.

    Hardened the way every other reader of this tree is, and for the same
    reason: ``{mount}/Users/{user_id}`` is bound **read-write** into that user's
    own sandbox, so every path component under it is model-plantable. Three
    consequences here specifically, because this walk crosses *all* users where
    the loader and the CLI each stay inside one:

    - a user entry is required to be a real directory rather than a symlink to
      one, so a link planted at another user's name cannot make this walk
      descend somewhere else and report a file against the wrong user;
    - the overlay directory is resolved and required to stay under its own
      user's tree, since ``config`` and ``skills`` are both ordinary entries a
      task can replace with a link. That rule is
      ``_loader.contained_overlay_dir``, shared with the loader, the memory CLI
      and the search reindex, and the **resolved** path is what is returned;
      the caller then opens it with ``_loader.open_overlay_dir`` and walks the
      descriptor, since the resolved path alone still leaves the check and the
      reads separated by a window in which the link can be swapped
      (ISSUE-344). The user directory comes back too, because that is the root
      the descriptor walk starts from;
    - nothing here opens a file. ``scandir`` stats, and the read that follows
      is ``inspect_overlay``'s, which refuses a FIFO — ``doctor`` runs on the
      daemon's start-up path, where a blocking ``open(2)`` has no timeout over
      it at all.
    """
    from .skills._loader import contained_overlay_dir  # noqa: PLC0415 - off the config-load path

    users_root = mount / "Users"
    try:
        entries = sorted(os.scandir(users_root), key=lambda e: e.name)
    except OSError:
        return []

    found: list[tuple[str, Path, Path]] = []
    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        user_dir = Path(entry.path)
        resolved = contained_overlay_dir(user_dir / bot_dir / "config" / "skills", user_dir)
        if resolved is None:
            # Resolves outside the user's own tree. Reported rather than
            # skipped: nothing else reports this directory, so a link pointing
            # clean out of the mount — the most clear-cut plant of the set —
            # was the one case nothing anywhere named. `None` in the third slot
            # is what the caller reads as "refused before it was opened".
            found.append((entry.name, user_dir, None))
            continue
        try:
            if not resolved.is_dir():
                continue
        except OSError:
            continue
        found.append((entry.name, user_dir, resolved))
    return found


def check_skill_overlays(config: "Config", probe: bool) -> CheckResult:
    """Every per-skill user overlay on the mount either binds, or is named here.

    An overlay is ``config/skills/<skill-name>.md`` appended to that skill's
    body whenever the skill loads. Nothing else in the system ever says a word
    about one: a file named for a skill that does not exist is silently never
    read, and so is one for a skill that takes no overlay, and so is one past
    the loading cap. Each looks configured from ``ls``, and the user's rule is
    simply absent from every prompt with nothing anywhere reporting it. That is
    the same failure class as the missing watermark and the devbox ``command not
    found`` — the defect is the absence of a signal rather than the presence of
    a bug.

    No process, no read past the cap, and ``probe`` is unused: this is a
    ``scandir`` per user plus one bounded read per overlay file.

    The gates are ``_loader.inspect_overlay``, shared with the ``memory
    skills`` inventory, so the two surfaces cannot disagree about which files
    are live. Two differences are deliberate:

    - **a disabled skill is not reported.** Its overlay binds again the moment
      the operator switches the skill back on, so it is a fact about the
      configuration rather than a defect in the file. The inventory does say
      so, because a user asking "is my customization live?" wants that answer;
      an operator sweeping for problems does not.
    - **no overlay content is quoted.** This runs across every user's tree, and
      the same result is rendered into the admin dashboard, so a filename is
      the most that may leave one user's directory. A filename is itself text
      the model wrote, so it goes through ``_overlay_label`` rather than
      straight into the detail.

    **FAIL is reserved for a misfiling.** A name on the denylist and a body
    past the loading cap are each a file a person can fix by renaming,
    shrinking or removing it, and each is the case the check exists for.
    Everything else ``inspect_overlay`` can report — an empty file, one that is
    not UTF-8, one this process was refused — also loads as nothing, but a
    transient ``EACCES`` on one user's file is not a broken deployment and must
    not turn the one status that alerts red.

    **A name that is not a skill splits, and the split is the whole of
    ISSUE-340.** This directory is inside the tree ``build_bwrap_cmd`` binds
    read-write into that user's sandbox, so one ``touch zzz.md`` from any
    ordinary task produces ``unknown_skill`` — and a deployment-scope FAIL that
    a task reaches by accident goes red often and is skipped past, which is
    worth less than no alert. So a name within a typo's distance of a real skill
    (``_overlay_near_miss``) keeps FAIL and carries the suggestion, since a
    misspelled overlay is a customization its author believes is live and this
    is the only surface that would ever say otherwise; anything further away
    WARNs and is still named in the detail. Neither status is silence: what
    changed is which one alerts.
    """
    name = "config.skill_overlays"
    if not config.has_workspace:
        return CheckResult(
            name, SKIP, "no workspace mount configured, so overlays are not read"
        )
    mount = Path(config.workspace_path)
    if not (mount / "Users").is_dir():
        return CheckResult(name, SKIP, f"{mount}/Users does not exist yet")

    try:
        from .skills._loader import (  # noqa: PLC0415
            OVERLAY_UNKNOWN_SKILL,
            inspect_overlay,
            load_skill_index,
            open_overlay_dir,
        )
        known = load_skill_index(config.skills_dir, bundled_dir=config.bundled_skills_dir)
    except Exception as exc:  # noqa: BLE001 - a check never raises
        return CheckResult(name, SKIP, f"the skill index could not be loaded: {exc}")

    dirs = _overlay_dirs(mount, config.bot_dir_name)
    total = 0
    dead: list[str] = []
    warned: list[str] = []
    # Directory-level refusals. Kept in their own list for two reasons. They
    # are not files, so measuring them against `total` rendered "1 of 0 overlay
    # file(s) are misfiled"; and they report at **WARN**, not FAIL, because a
    # sandboxed task can produce one at will — `ln -s /tmp config` inside its
    # own workspace — and a deployment-scope red an attacker can raise on
    # demand is the aimable alert ISSUE-340 split this check to avoid. That is
    # also the severity this module already gives a symlinked overlay *file*:
    # it loads as nothing and belongs in the report, but it is not the
    # misfiling a person fixes by renaming or shrinking, which is what
    # `_OVERLAY_FATAL_REASONS` is reserved for. Nothing about the safety half
    # turns on the severity — the link is refused either way, and no file from
    # behind it is opened or named.
    dir_findings: list[str] = []
    for user_id, user_dir, overlay_dir in dirs:
        if overlay_dir is None:
            dir_findings.append(
                _overlay_label(user_id, f"{config.bot_dir_name}/config/skills",
                               _OVERLAY_DIR_OUTSIDE_TREE)
            )
            continue
        # Opened one user at a time rather than all of them up front: this
        # walks every tree on the mount, and holding a descriptor per user
        # for the length of the sweep is a file-table cost for nothing.
        dir_fd = open_overlay_dir(user_dir, config.bot_dir_name, "config", "skills")
        if dir_fd is None:
            # `contained_overlay_dir` passed and this did not, so the two
            # disagree — deliberately: it accepts a symlink landing back inside
            # the user's own tree and the descriptor walk refuses one at any
            # component. Every reader now takes the strict answer, so this
            # user's overlays reach no prompt at all, which is exactly the
            # misfiling this check exists to name. The prompt loader degrades
            # silently and logs at `debug` (it runs once per eager skill per
            # task); this is the report that posture depends on (ISSUE-344).
            dir_findings.append(
                _overlay_label(user_id, f"{config.bot_dir_name}/config/skills",
                               _OVERLAY_DIR_UNOPENABLE)
            )
            continue
        try:
            # `scandir` on the descriptor rather than `overlay_dir.glob`, so the
            # listing comes from the directory that passed. The dotfile filter
            # `glob` applied is kept, and the asymmetry with the search reindex
            # and `skills overlays` is deliberate: those two attach no severity
            # to what they list, and this check does. `_classify_unknown_overlay`
            # reads `.developer.md` as a near-miss of `developer` and buckets it
            # `dead`, so listing dotfiles here would let any sandboxed task turn
            # a deployment-scope check red with one `touch` — the aimable alert
            # ISSUE-340 split this check to avoid.
            with os.scandir(dir_fd) as entries:
                names = sorted(
                    e.name for e in entries
                    if e.name.endswith(".md") and not e.name.startswith(".")
                )
        except OSError:
            os.close(dir_fd)
            continue
        try:
            for entry_name in names:
                total += 1
                path = overlay_dir / entry_name
                found = inspect_overlay(path, known_skills=known, dir_fd=dir_fd)
                if found.reason == OVERLAY_UNKNOWN_SKILL:
                    # The one reason a task produces with a single `touch`, so
                    # the severity turns on what the name looks like rather
                    # than on the reason alone. See ISSUE-340 and
                    # `_OVERLAY_FATAL_REASONS`.
                    fails, note = _classify_unknown_overlay(found.skill, known)
                    bucket = dead if fails else warned
                    bucket.append(_overlay_label(user_id, path.name, note))
                elif found.reason in _OVERLAY_FATAL_REASONS:
                    dead.append(_overlay_label(user_id, path.name, found.reason))
                elif found.reason is not None:
                    # Empty, not UTF-8, or a read this process was refused. Each
                    # loads as nothing and so belongs in the report, but none is
                    # a misfiling an operator acts on the way a renamed or
                    # shrunk file is, and a transient EACCES on one user's file
                    # must not turn a deployment-scope check red.
                    warned.append(_overlay_label(user_id, path.name, found.reason))
                elif found.warnings:
                    warned.append(
                        _overlay_label(user_id, path.name, ", ".join(found.warnings))
                    )
        finally:
            os.close(dir_fd)

    # `dir_findings` as well as `total`, because a refused directory contributes
    # no files: a check that returned OK here would report "no per-skill
    # overlays filed" for a user whose whole directory just stopped being
    # readable, which is the reassuring direction.
    if not total and not dead and not dir_findings:
        return CheckResult(
            name, OK,
            f"no per-skill overlays filed under {mount}/Users/*/{config.bot_dir_name}/config/skills",
        )

    #: A directory is not one of `total` overlay files, so it gets a clause of
    #: its own rather than a place in that fraction — counting it there read
    #: "1 of 0 overlay file(s) are misfiled" for a lone refused tree, and
    #: understated the ratio wherever one sat beside another user's good files.
    def _dir_clause() -> str:
        return (
            f"{len(dir_findings)} overlay director(y/ies) could not be read, so "
            f"none of those users' overlays loads: {_overlay_list(dir_findings)}"
        )

    if dead:
        detail = (
            f"{len(dead)} of {total} overlay file(s) are misfiled and will never "
            f"be loaded: {_overlay_list(dead)}"
        )
        if warned:
            # Never let a FAIL swallow the WARN list. Before ISSUE-340 split
            # `unknown_skill`, every one of these was fatal and so every one
            # was named; afterwards a single planted typo would have reported
            # "1 of 21" and hidden the other twenty — including a real overlay
            # sitting just under the loading cap — which is a count that reads
            # in the reassuring direction and an alert an attacker can aim.
            detail += (
                f"; {len(warned)} more reach no prompt or need a look: "
                f"{_overlay_list(warned)}"
            )
        if dir_findings:
            detail += f"; {_dir_clause()}"
        return CheckResult(
            name, FAIL, detail,
            remedy=(
                "A file here is only read when its name is a known skill that takes "
                "an overlay and its body is under the loading cap. A `did you mean` "
                "is a filename one or two characters off a real skill and a `names "
                "the X skill` is one built around a real name, so the rules in "
                "either reach no prompt at all — rename it to `X.md`. "
                + _OVERLAY_WARN_REMEDY
            ),
        )
    if warned or dir_findings:
        parts = []
        if warned:
            parts.append(
                f"{len(warned)} of {total} overlay file(s) need a look: "
                f"{_overlay_list(warned)}"
            )
        if dir_findings:
            parts.append(_dir_clause())
        return CheckResult(
            name, WARN, "; ".join(parts), remedy=_OVERLAY_WARN_REMEDY,
        )
    return CheckResult(
        name, OK, f"{total} overlay file(s) across {len(dirs)} user tree(s), all load"
    )


#: Shared by the WARN result and by the tail of the FAIL result, because a
#: FAIL now carries the warned files too and an operator reading it needs the
#: same glossary either way.
_OVERLAY_WARN_REMEDY = (
    "over_warn_bytes: the file is within a few KB of the loading cap, past "
    "which it stops reaching any prompt at all — shrink it, or move the rules "
    "that belong to another skill into that skill's own overlay. "
    "shallow_heading: a `# ` or `## ` heading is demoted to `#### ` at load "
    "time, because at its written level it would end the skill's own section. "
    "unknown_skill with `a copy of X.md`: an editor or a task left a backup "
    "beside the real overlay — delete it. unknown_skill on its own: the name "
    "resembles no skill, so it is most likely a scratch file — delete it, or "
    "rename it if it was meant to be an overlay. empty / overlay_not_utf8 / "
    "overlay_is_a_symlink / overlay_not_a_regular_file / overlay_unreadable: "
    "the file is there and contributes nothing to any prompt. "
    "dir_not_openable / dir_outside_user_tree: these name a directory rather "
    "than a file, and none of that user's overlays is read by anything. The "
    "path has to be a chain of plain directories inside the user's own tree: "
    "the usual cause is a symlink at `config` or `skills` (replace it with a "
    "real directory and move the files into it), but an unreadable directory "
    "or a regular file left at `skills` reads the same way, so check what is "
    "actually there before assuming a link. Run "
    "`istota-skill skills overlays` as that user for the per-file verdict."
)


def _overlay_list(items: list[str]) -> str:
    shown = ", ".join(items[:_OVERLAY_REPORT_LIMIT])
    if len(items) > _OVERLAY_REPORT_LIMIT:
        shown += f", and {len(items) - _OVERLAY_REPORT_LIMIT} more"
    return shown


# ---------------------------------------------------------------------------
# skills.plugins, skills.plugin_imports
# ---------------------------------------------------------------------------

#: Where `istota-stack plugins sync` takes wheels from, as the daemon and web
#: containers see it: the stack binds the parent, `/app/plugins`, read-only.
PLUGIN_WHEEL_DIR = Path("/app/plugins/src")

#: How long one plugin's import probe gets.
PLUGIN_IMPORT_TIMEOUT = 30

#: The only variables the import probe hands its child, taken from this
#: process when set. Never the daemon's environment as a whole, which carries
#: `ISTOTA_SECRET_KEY`, since the child runs the plugin's top-level code.
PLUGIN_IMPORT_ENV = ("PATH", "HOME", "LANG", "PYTHONPATH")

_PLUGIN_ITEM_CHARS = 120

_PLUGIN_CLASH_NOTE = (
    "clashes_with_bundled and duplicate_plugin mean two packages claim one "
    "skill name: rename the entry point."
)


def _plugin_remedy(stack: str, checkout: str) -> str:
    """The advice for where this runs: the image makes ``/app/plugins``, synced
    or not, and nothing else has it or an ``istota-stack`` to sync with."""
    return stack if PLUGIN_WHEEL_DIR.parent.is_dir() else checkout


def _plugin_text(value: object) -> str:
    return _probe_output_line(str(value), _PLUGIN_ITEM_CHARS)


def _plugin_discovery(config: "Config"):
    """``(accepted, every_plugin, problems)``; raises when the group cannot be read.

    Discovery and the clash rule are the loader's own, so this and the index
    agree about which plugin is in it. A fresh process fills its own cache.
    """
    from .skills._loader import discover_plugin_skills, plugin_problems  # noqa: PLC0415

    plugins, _ = discover_plugin_skills()
    problems = plugin_problems(config.bundled_skills_dir)
    clashed = {p.name for p in problems if p.reason == "clashes_with_bundled"}
    accepted = {name: meta for name, meta in plugins.items() if name not in clashed}
    return accepted, plugins, problems


def _plugin_line(name: str, meta) -> str:  # noqa: ANN001
    dist = meta.plugin_dist or "no distribution metadata"
    return _plugin_text(f"{name}: {dist} ({meta.module})")


def _unloaded_wheels(wheel_dir: Path, plugins: dict, problems: list) -> list[str] | None:
    """Wheel filenames in ``wheel_dir`` that no plugin and no problem came from.

    ``None`` when the directory cannot be listed. Compared by normalized
    distribution name, since a wheel's filename escapes the name's ``-``.
    """
    from .lib.skill_module import normalize_dist_name, wheel_dist_name  # noqa: PLC0415

    known: set[str] = set()
    labels = [meta.plugin_dist for meta in plugins.values()] + [p.dist for p in problems]
    for label in labels:
        dist_name = label.split(" ", 1)[0]
        if dist_name:
            known.add(normalize_dist_name(dist_name))
    try:
        filenames = sorted(entry.name for entry in os.scandir(wheel_dir))
    except OSError:
        return None
    unloaded: list[str] = []
    for filename in filenames:
        if not filename.endswith(".whl"):
            continue
        if wheel_dist_name(filename) not in known:
            unloaded.append(_plugin_text(filename))
    return unloaded


def check_skill_plugins(
    config: "Config", probe: bool, *, wheel_dir: Path | None = None,
) -> list[CheckResult]:
    """Which skill plugins loaded, which did not and why, and which wheels went unseen.

    The loader never raises for a plugin and logs its problems at DEBUG only,
    so this is where a plugin that is installed and not running goes red.
    ``clashes_with_bundled`` and ``duplicate_plugin`` are FAIL like the rest:
    something the operator installed is not running.

    **The wheel comparison covers what discovery cannot see.**
    Discovery keeps only the first distribution of a name across
    ``sys.path`` and then the plugins directory, so a plugin whose
    distribution the image's venv already has is invisible: no entry point
    and no problem. A wheel in ``wheel_dir`` (default ``PLUGIN_WHEEL_DIR``)
    whose distribution produced neither is a FAIL. No result when the
    directory is absent, which is every shape but the stack with plugins.

    A ``cli: true`` plugin with no ``__main__.py`` WARNs: its CLI cannot run.
    Imports no plugin and spawns nothing, so ``probe`` is unused; importing is
    ``skills.plugin_imports``'s, under ``--deep``.
    """
    name = "skills.plugins"
    if wheel_dir is None:
        wheel_dir = PLUGIN_WHEEL_DIR
    try:
        accepted, plugins, problems = _plugin_discovery(config)
    except Exception as exc:  # noqa: BLE001 - a check never raises
        return [CheckResult(
            name, FAIL,
            f"the istota.skills entry points could not be read: {type(exc).__name__}: {_plugin_text(exc)}",
            remedy="An installed distribution's metadata is unreadable. " + _plugin_remedy(
                "Remove the wheel from plugins/src/ and run `istota-stack plugins sync`.",
                "Remove the distribution with `uv pip uninstall`.",
            ),
        )]

    results: list[CheckResult] = []
    if accepted:
        detail = "; ".join(_plugin_line(n, accepted[n]) for n in sorted(accepted))
    else:
        detail = "none loaded" if problems else "none installed"
    results.append(CheckResult(name, OK, detail))

    if problems:
        shown = [
            _plugin_text(f"{p.name} ({p.dist or 'no distribution metadata'}): {p.reason}")
            for p in problems
        ]
        results.append(CheckResult(
            f"{name}.problems", FAIL,
            f"{len(problems)} installed plugin(s) not loaded: {'; '.join(shown)}",
            remedy=_plugin_remedy(
                "Fix the plugin, or remove its wheel from plugins/src/, then run "
                "`istota-stack plugins sync`. ",
                "Fix the plugin and install it again with `uv pip install -e <folder>`, "
                "or remove it with `uv pip uninstall <distribution>`. ",
            ) + _PLUGIN_CLASH_NOTE,
        ))

    if wheel_dir.is_dir():
        unloaded = _unloaded_wheels(wheel_dir, plugins, problems)
        if unloaded is None:
            results.append(CheckResult(
                f"{name}.wheels", WARN, f"{wheel_dir} could not be listed",
                remedy=f"Check that {wheel_dir} is a directory this process can read.",
            ))
        elif unloaded:
            results.append(CheckResult(
                f"{name}.wheels", FAIL,
                f"{len(unloaded)} wheel(s) in {wheel_dir} load as no plugin: {', '.join(unloaded)}",
                remedy="Run `istota-stack plugins sync`. If the wheel was synced, the image's "
                       "venv already has a distribution of that name and it wins: rename the "
                       "plugin's distribution.",
            ))
        else:
            results.append(CheckResult(
                f"{name}.wheels", OK, f"every wheel in {wheel_dir} is a loaded or reported plugin",
            ))

    no_main = [
        _plugin_line(n, accepted[n]) for n in sorted(accepted)
        if accepted[n].cli and not (Path(accepted[n].skill_dir) / "__main__.py").is_file()
    ]
    if no_main:
        results.append(CheckResult(
            f"{name}.entry", WARN,
            f"cli: true with no __main__.py, so the CLI cannot run: {'; '.join(no_main)}",
            remedy="Add the bundled __main__.py template to the package" + _plugin_remedy(
                ", rebuild the wheel and run `istota-stack plugins sync`.",
                " and install it again with `uv pip install -e <folder>`.",
            ),
        ))
    return results


def _plugin_import_env() -> dict[str, str]:
    return {key: os.environ[key] for key in PLUGIN_IMPORT_ENV if key in os.environ}


def check_skill_plugin_imports(config: "Config", probe: bool) -> CheckResult | list[CheckResult]:
    """Whether each loaded plugin's package imports, in a child process.

    Discovery locates a plugin without importing it, so a missing dependency
    (a wheel is installed ``--no-deps``) or an ``__init__`` that raises shows
    first when a task spawns the CLI. This imports each one with
    ``lib/skill_module.plugin_import_argv``, the synced tree on the child's
    path as a CLI run has it, under ``PLUGIN_IMPORT_TIMEOUT``,
    with an environment of ``PLUGIN_IMPORT_ENV`` alone, because the child runs
    the plugin's top-level code and the daemon's environment holds the master
    key. ``-P`` keeps the working directory off ``sys.path``.

    In ``DEEP_CHECKS``: it spawns one process per plugin, so the boot run, the
    hourly sweep and the self-check heartbeat never reach it. WARN, not FAIL:
    the plugin is loaded and its CLI will fail with the same error, which the
    proxy returns to the task.
    """
    from .lib.skill_module import plugin_import_argv, valid_plugin_value  # noqa: PLC0415

    name = "skills.plugin_imports"
    if not probe:
        return CheckResult(name, SKIP, "probe disabled: no plugin was imported")
    try:
        accepted, _, _ = _plugin_discovery(config)
    except Exception:  # noqa: BLE001 - a check never raises
        return CheckResult(name, SKIP, "the istota.skills entry points could not be read; "
                                       "skills.plugins reports why")
    if not accepted:
        return CheckResult(name, OK, "none installed")

    env = _plugin_import_env()
    results: list[CheckResult] = []
    for skill in sorted(accepted):
        module = accepted[skill].module
        result_name = f"{name}.{skill}"
        if not valid_plugin_value(module):
            results.append(CheckResult(result_name, SKIP, "not a single package name; not imported"))
            continue
        ran = _run(plugin_import_argv(module),
                   timeout=PLUGIN_IMPORT_TIMEOUT, env=env)
        if ran is None:
            results.append(CheckResult(
                result_name, WARN,
                f"import {module} did not finish within {PLUGIN_IMPORT_TIMEOUT}s or could not start",
                remedy="Its CLI will fail the same way. Check the package's top-level code.",
            ))
        elif ran.returncode != 0:
            lines = (ran.stderr or "").strip().splitlines()
            last = _plugin_text(lines[-1]) if lines else f"exit {ran.returncode}, no output"
            results.append(CheckResult(
                result_name, WARN, f"import {module} failed: {last}",
                remedy=_plugin_remedy(
                    "A plugin is installed without dependencies and its package must import "
                    "on what the image's venv holds. Fix the plugin and sync it again.",
                    "Fix the plugin and install it again with `uv pip install -e <folder>`, "
                    "or install the istota extra it needs. A server installs a plugin "
                    "without its dependencies.",
                ),
            ))
        else:
            results.append(CheckResult(result_name, OK, f"import {module} succeeded"))
    return results


# ---------------------------------------------------------------------------
# talk.signaling.*
# ---------------------------------------------------------------------------
#
# Four checks over the Talk signaling transport, and **none of them
# authenticates to the signaling server or joins a room**. That is a
# constraint rather than an economy: doctor runs on a scheduler interval, on
# the daemon's start-up path and behind the admin Health pane, and a check that
# opened a signaling session would have to POST `participants/active` for some
# room to do it — putting a phantom istota participant into a live room's
# member list every time somebody loaded a dashboard, and emitting a
# participant-list refresh to everyone in it.
#
# So `talk.signaling_reachable` reads the `welcome` frame, which the server
# sends *before* any hello, and closes. `talk.signaling_auth` reads
# `/cloud/capabilities`, which mints nothing. `talk.signaling_watchers` reads
# in-process counters and makes no request at all.
#
# One qualification, because the reachability check's own docstring would
# otherwise read as a stronger claim than it is: with `[talk.signaling] url`
# empty — the documented normal case — resolving the HPB URL means an
# authenticated `GET /v3/signaling/settings` as the bot, which mints a
# 60-second JWT that is read for its `server` field and never used. What none
# of these does is authenticate to the *signaling server* or create a Talk
# session; the memo below bounds the token to one per TTL.

# How long the whole reachability probe gets: the settings call, the connect
# and the first frame, against one deadline rather than one budget each. Its
# own name rather than `PROBE_TIMEOUT`, which is the budget for spawning a
# binary — these are network round trips to two different hosts, and coupling
# them would mean a subprocess timeout tuning decided how long a WebSocket
# handshake may take.
#
# **A deadline, because the legs are sequential and this runs on the daemon's
# start-up path** (`scheduler.run_startup_checks`) and behind the admin Health
# pane. Handing the same number to each leg made a slow Nextcloud followed by a
# slow HPB cost twice what the constant says, and inside the socket leg
# `open_timeout` plus a first-frame wait doubled it again. `talk.signaling_auth`
# spends its own budget on top, since it reads a different endpoint and is not
# covered by the memo, so the worst case an operator can meet is two of these.
SIGNALING_PROBE_TIMEOUT = 10

# The floor a leg is given once the deadline is nearly spent. A leg handed
# ~0s fails instantly with a timeout that says nothing about the host, so the
# probe would report "unreachable" for a server it never dialled.
_SIGNALING_MIN_LEG = 1.0

# How long a reachability answer is reused. One doctor run asks two checks the
# same question, and probing twice would double the OCS settings call and the
# connect on the hourly sweep and on every admin page load. Short enough that a
# rerun a minute later is a fresh answer, which is what an operator watching a
# server come back up expects of a diagnostic.
_SIGNALING_PROBE_TTL = 15.0

_signaling_probe_memo: "tuple[float, tuple, _SignalingProbe] | None" = None


# Why a probe did not answer, where the three reasons want three different
# findings. Inferring them from an empty URL instead collapses the first two,
# which are a deployment that refuses to boot and a deployment that boots and
# polls — opposite answers to "is anything wrong here".
BLOCKED_LIBRARY = "library"          # `enabled = true`, no websockets: a refusal
BLOCKED_UNAVAILABLE = "unavailable"  # no HPB registered, or Talk did not say
BLOCKED_UNREACHABLE = "unreachable"  # a URL that resolved and did not answer


@dataclass(frozen=True)
class _SignalingProbe:
    """What one unauthenticated look at the HPB established.

    ``error`` is the whole verdict and ``blocker`` is its class: a probe that
    could not import the library, could not resolve a URL or could not read a
    frame reports why, and ``features`` is empty. The fields are not
    independent — a caller must read ``error`` first, because "no features" is
    equally what an unreachable server and a server advertising nothing look
    like, and those want different findings.
    """

    url: str
    version: str
    features: tuple[str, ...]
    error: str
    blocker: str = ""


def reset_signaling_probe_memo() -> None:
    """Forget the cached reachability answer. Test-teardown helper."""
    global _signaling_probe_memo
    _signaling_probe_memo = None


def _signaling_precondition(
    name: str, config: "Config", *, probe: bool = True, probe_detail: str = ""
) -> "CheckResult | None":
    """The SKIP arms every signaling check opens with, or None to carry on.

    Two arms, and the second is optional. ``talk.signaling_watchers`` reads
    in-process counters and issues no request, so it has the gate and
    deliberately no probe arm; passing no ``probe_detail`` is what says so, and
    is why that check's ``probe`` argument stays unread rather than being
    forwarded here — forwarding it would turn a check that answers under
    ``probe=False`` into one that SKIPs.
    """
    reason = _signaling_gate(config)
    if reason:
        return CheckResult(name, SKIP, reason, scope=DEPLOYMENT)
    if probe_detail and not probe:
        return CheckResult(name, SKIP, probe_detail, scope=DEPLOYMENT)
    return None


def _signaling_gate(config: "Config") -> str:
    """"" when the signaling checks should run, else the reason to SKIP.

    Off is the default and is a supported shape rather than a misconfiguration
    — a deployment with no high-performance backend keeps the Talk poller,
    which is the capability floor — so this must never report a finding.
    """
    talk = getattr(config, "talk", None)
    if talk is None or not getattr(talk, "enabled", False):
        return "Talk is disabled"
    sig = getattr(talk, "signaling", None)
    if sig is None or not getattr(sig, "enabled", False):
        return "Talk signaling is disabled ([talk.signaling] enabled)"
    return ""


def _run_off_loop(make_coro, timeout: float):
    """Run one coroutine to completion on a private loop, from any context.

    doctor is reached from plain threads: the CLI, the daemon's start-up and
    the scheduler's threads, including the background-check thread that runs
    the heartbeat. A private loop on a private thread is correct from all of
    them and stays correct if a later caller ever runs on a loop, where ``asyncio.run`` would raise. It also keeps this off the
    persistent runtime, whose pooled ``TalkClient`` belongs to the scheduler's
    loop and refuses a foreign one outright.

    **The coroutine is bounded here, not only joined here.** Leaving the bound
    to the coroutine and joining for a bit longer is what leaks a thread: the
    socket leg's own limits are an ``open_timeout`` *plus* a first-frame wait
    *plus* a close, so a server that completes the handshake slowly and then
    sends nothing outlives any join sized for one of them — the caller gets a
    timeout naming the wrong number while the thread and its socket stay live.
    One ``wait_for`` around the whole body makes the bound the thing the caller
    asked for; the join is a second past it, as a backstop for a coroutine that
    cannot be cancelled.

    Returns ``(value, error)``. Never raises: the caller is a check.
    """
    import asyncio

    box: dict = {}

    def target() -> None:
        try:
            box["value"] = asyncio.run(
                asyncio.wait_for(make_coro(), timeout=timeout)
            )
        except BaseException as exc:  # noqa: BLE001 — reported, not propagated
            box["error"] = exc

    thread = threading.Thread(target=target, name="doctor-signaling", daemon=True)
    thread.start()
    thread.join(timeout + 1.0)
    if thread.is_alive():
        return None, f"did not return within {timeout:.0f}s"
    exc = box.get("error")
    if exc is not None:
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
            return None, f"timed out after {timeout:.0f}s"
        return None, f"{type(exc).__name__}: {exc}"
    return box.get("value"), ""


def _signaling_settings(config: "Config", timeout: float):
    """Talk's signaling settings for the bot account, or the reason there are none.

    A short-lived ``TalkClient`` rather than the persistent singleton, which is
    bound to the scheduler's loop and would refuse this thread. One cheap OCS
    GET; it mints a 60-second token that is read for its ``server`` field, never
    used, and never logged.
    """
    from .transport.talk import signaling as sig

    async def _fetch():
        from istota.nextcloud.talk import TalkClient

        client = TalkClient(config, timeout=timeout)
        try:
            return await client.get_signaling_settings()
        finally:
            await client.aclose()

    payload, error = _run_off_loop(_fetch, timeout)
    if error:
        return None, error
    return sig.parse_settings(payload, nextcloud_url=config.nextcloud.url), ""


def _signaling_welcome_frame(ws_url: str, timeout: float):
    """Connect, read the first frame, close. No hello, so no session.

    The server has its own 2-second deadline for a hello after connecting
    (``hub.go:113``), so closing without one is the ordinary way a client that
    only wanted the feature list leaves.

    The per-stage limits are deliberately a fraction of the caller's budget
    rather than all of it: ``_run_off_loop`` bounds the whole coroutine, and a
    handshake and a first frame each given the full number would let the pair
    run to twice it before that outer bound noticed.

    No ``proxy`` argument, which is a decision rather than an omission. On
    ``websockets`` 15 and later the default follows the process's
    ``HTTPS_PROXY``/``ALL_PROXY`` — and the watcher this is a diagnostic for
    will use the same library with the same default, so overriding it here
    would have the check answer about a route the runtime does not take. It is
    also not a parameter on 14, which the floor still admits.
    """
    import asyncio
    import json

    from .transport.talk import signaling as sig

    handshake = max(timeout / 2.0, 1.0)

    async def _read():
        websockets = sig.require_websockets()
        async with websockets.connect(
            ws_url, open_timeout=handshake, close_timeout=2,
        ) as socket:
            raw = await asyncio.wait_for(socket.recv(), timeout=handshake)
        return json.loads(raw)

    frame, error = _run_off_loop(_read, timeout)
    if error:
        return {}, error
    return frame if isinstance(frame, dict) else {}, ""


def _signaling_capabilities(config: "Config", timeout: float):
    """``/cloud/capabilities``, or the reason it could not be read.

    Synchronous and off the signaling path entirely: it is the request the
    daemon already makes to find out what this Nextcloud supports, and it mints
    no credential of any kind.
    """
    from .nextcloud.capabilities import fetch_capabilities

    try:
        return fetch_capabilities(config, timeout=timeout), ""
    except Exception as exc:  # noqa: BLE001 — a check never raises
        return None, f"{type(exc).__name__}: {exc}"


def _signaling_probe(config: "Config") -> _SignalingProbe:
    """Resolve the HPB URL and read its ``welcome``, memoized for a few seconds."""
    global _signaling_probe_memo

    sig_config = config.talk.signaling
    # The account is in the key because with no configured URL the answer is
    # derived from a call authenticated as that account, so two configs sharing
    # a Nextcloud URL and differing in credentials do not share an answer.
    key = (
        sig_config.url,
        getattr(config.nextcloud, "url", ""),
        getattr(config.nextcloud, "username", ""),
    )

    memo = _signaling_probe_memo
    if memo is not None and memo[1] == key and (time.monotonic() - memo[0]) < _SIGNALING_PROBE_TTL:
        return memo[2]

    probe = _probe_signaling(
        config, sig_config, time.monotonic() + SIGNALING_PROBE_TIMEOUT,
    )
    _signaling_probe_memo = (time.monotonic(), key, probe)
    return probe


def _probe_signaling(config, sig_config, deadline: float) -> _SignalingProbe:
    from .transport.talk import signaling as sig

    def remaining() -> float:
        return max(deadline - time.monotonic(), _SIGNALING_MIN_LEG)

    # Before anything reaches the network: a deployment with `enabled = true`
    # and no library refuses to boot, so reporting "connection refused" here
    # would name the wrong fault and send an operator to look at a server that
    # is fine.
    try:
        sig.require_websockets()
    except sig.SignalingUnavailable as exc:
        return _SignalingProbe("", "", (), str(exc), BLOCKED_LIBRARY)

    if sig_config.url:
        source = sig_config.url
    else:
        settings, error = _signaling_settings(config, remaining())
        if error:
            return _SignalingProbe(
                "", "", (),
                f"Talk's signaling settings could not be read: {error}",
                BLOCKED_UNAVAILABLE,
            )
        reason = sig.hpb_unavailable_reason(settings)
        if reason is not None:
            return _SignalingProbe("", "", (), reason, BLOCKED_UNAVAILABLE)
        source = settings.server

    try:
        ws_url = sig.websocket_url(source)
    except ValueError as exc:
        return _SignalingProbe("", "", (), str(exc), BLOCKED_UNAVAILABLE)

    frame, error = _signaling_welcome_frame(ws_url, remaining())
    if error:
        return _SignalingProbe(
            ws_url, "", (), f"{ws_url}: {error}", BLOCKED_UNREACHABLE,
        )

    features = sig.parse_welcome(frame)
    welcome = frame.get("welcome") if isinstance(frame, dict) else None
    version = ""
    if isinstance(welcome, dict) and isinstance(welcome.get("version"), str):
        version = welcome["version"]
    if not features:
        return _SignalingProbe(
            ws_url, version, (),
            f"{ws_url} answered, but the frame carried no feature list",
            BLOCKED_UNREACHABLE,
        )
    return _SignalingProbe(ws_url, version, features, "")


def check_signaling_reachable(config: "Config", probe: bool) -> CheckResult:
    """Does the high-performance backend answer, and can we tell where it is.

    Unauthenticated: the ``welcome`` frame precedes the hello, so this opens a
    socket, reads one frame and closes without creating a signaling session or
    a Talk participant row. See the section header for why that matters.
    """
    name = "talk.signaling_reachable"
    skipped = _signaling_precondition(
        name, config, probe=probe,
        probe_detail=(
            "reachability cannot be observed without a network request "
            "(probe disabled)"
        ),
    )
    if skipped is not None:
        return skipped

    result = _signaling_probe(config)
    if result.error:
        # A deployment with no backend registered has nothing for this check
        # to reach, and `talk.signaling_auth` already FAILs it with the remedy
        # that fixes it. A second FAIL here would name a configuration fault
        # under a check called "reachable" and page an operator twice for one
        # cause — the same reason the chat-relay check SKIPs rather than
        # asserting a fault it did not observe.
        if result.blocker == BLOCKED_UNAVAILABLE:
            return CheckResult(
                name, SKIP,
                f"{result.error}; there is no backend URL to reach. See "
                "talk.signaling_auth",
                scope=DEPLOYMENT,
            )

        # The missing library is the other startup refusal, so it is a fault
        # rather than a question this check could not answer.
        if result.blocker == BLOCKED_LIBRARY:
            return CheckResult(
                name, FAIL, result.error,
                remedy=(
                    "Install the signaling extra (`uv sync --extra "
                    "signaling`), or set [talk.signaling] enabled = false to "
                    "keep the Talk poller. The daemon refuses to start "
                    "as configured."
                ),
                scope=DEPLOYMENT,
            )

        return CheckResult(
            name, FAIL, result.error,
            remedy=(
                "Check that the nextcloud-spreed-signaling server is running "
                "and that this host can reach it, and that [talk.signaling] "
                "url — when set — names the route the daemon should take. "
                "Inbound Talk is not dead meanwhile: watchers retry on a "
                "backoff and the reconciliation pass keeps fetching the rooms "
                "that are behind, so messages arrive within "
                "[talk.signaling] room_sync_interval rather than within a "
                "second. Setting enabled = false returns the deployment to the "
                "Talk poller."
            ),
            scope=DEPLOYMENT,
        )

    version = result.version or "an unreported version"
    return CheckResult(
        name, OK,
        f"{result.url} answered a welcome frame ({version}, "
        f"{len(result.features)} features)",
        scope=DEPLOYMENT,
    )


def check_signaling_chat_relay(config: "Config", probe: bool) -> CheckResult:
    """Does the server relay chat payloads, or only bare refreshes.

    Read from the ``welcome`` frame rather than from a version string, because
    that is what the runtime does: the feature is what the server advertises,
    not what its release notes say. Talk treats it as optional
    (``Manager.php:210-215``), so an older server connects perfectly and simply
    never sends a comment — which is a working deployment, one fetch per
    message more expensive than it needs to be, and is therefore a warning
    rather than a failure.
    """
    name = "talk.signaling_chat_relay"
    skipped = _signaling_precondition(
        name, config, probe=probe,
        probe_detail=(
            "the advertised feature list cannot be read without a network "
            "request (probe disabled)"
        ),
    )
    if skipped is not None:
        return skipped

    result = _signaling_probe(config)
    if result.error:
        # A server we could not reach advertises nothing we can read. Calling
        # that "no chat-relay" would name the wrong fault and send an operator
        # to upgrade a server that is merely down.
        return CheckResult(
            name, SKIP,
            "the server's feature list could not be read; see "
            "talk.signaling_reachable for why",
            scope=DEPLOYMENT,
        )

    from .transport.talk import signaling as sig

    if sig.CHAT_RELAY_FEATURE in result.features:
        return CheckResult(
            name, OK,
            f"{result.url} advertises chat-relay", scope=DEPLOYMENT,
        )

    return CheckResult(
        name, WARN,
        f"{result.url} does not advertise chat-relay, so every chat event "
        "arrives as a bare refresh and each one costs a fetch of the room",
        remedy=(
            "Upgrade the signaling server to 2.1.0 or later. Inbound Talk "
            "still works meanwhile — the latency win is unaffected, only the "
            "saved request is lost."
        ),
        scope=DEPLOYMENT,
    )


def _spreed_signaling_capabilities(payload) -> dict:
    node = payload
    for key in ("capabilities", "spreed", "config", "signaling"):
        if not isinstance(node, dict):
            return {}
        node = node.get(key)
    return node if isinstance(node, dict) else {}


def check_signaling_auth(config: "Config", probe: bool) -> CheckResult:
    """Talk's own half: an external signaling mode, and a hello-v2 token key.

    Reads ``/cloud/capabilities`` and mints nothing — the settings endpoint
    would answer the mode question too and would mint a token to do it, once
    per doctor run for ever. The mode verdict comes from
    ``signaling.signaling_mode_reason``, the same predicate the startup refusal
    reads through the settings payload, so the warning an operator gets here
    and the refusal they get on the next restart cannot disagree.
    """
    name = "talk.signaling_auth"
    skipped = _signaling_precondition(
        name, config, probe=probe,
        probe_detail=(
            "Talk's capabilities cannot be read without a network request "
            "(probe disabled)"
        ),
    )
    if skipped is not None:
        return skipped

    from .transport.talk import signaling as sig

    payload, error = _signaling_capabilities(config, SIGNALING_PROBE_TIMEOUT)
    if error:
        return CheckResult(
            name, WARN,
            f"Talk's capabilities could not be read: {error}",
            remedy=(
                "Check the Nextcloud URL and the bot account's credentials. "
                "Until this answers, whether the deployment has a "
                "high-performance backend at all is unknown, and "
                "[talk.signaling] enabled = true refuses to start without one."
            ),
            scope=DEPLOYMENT,
        )

    caps = _spreed_signaling_capabilities(payload)
    mode = caps.get("mode")

    # `capabilities.spreed.config.signaling.mode` was read off the deployment
    # this design was verified against, which is why the check asks it here
    # rather than paying for the settings call and its token. It is still a key
    # a *different* Talk version may not publish, and the difference between
    # "not published" and "internal" is the difference between a working
    # deployment and a broken one — so an absent key reports what it did not
    # find instead of falling through `signaling_mode_reason`'s unreadable-mode
    # arm and FAILing a deployment whose HPB is fine. The other reader of that
    # arm is the startup refusal, which reads the settings endpoint, where an
    # unreadable mode really is a fault.
    if mode is None:
        return CheckResult(
            name, WARN,
            "Talk's capabilities carry no spreed.config.signaling.mode, so "
            "whether a high-performance backend is registered cannot be "
            "answered without minting a token",
            remedy=(
                "Check talk.signaling_reachable, which reads the signaling "
                "settings and does resolve the mode, and confirm with "
                "occ talk:signaling:list."
            ),
            scope=DEPLOYMENT,
        )

    mode_reason = sig.signaling_mode_reason(mode)
    if mode_reason is not None:
        return CheckResult(
            name, FAIL, mode_reason,
            remedy=(
                "Register a signaling server with Talk "
                "(occ talk:signaling:add, then occ talk:signaling:list to "
                "confirm), or set [talk.signaling] enabled = false to keep the "
                "Talk poller."
            ),
            scope=DEPLOYMENT,
        )

    # Never echoed, only tested for presence. It is a *public* key, so this is
    # hygiene rather than a boundary — but a check's detail is one line saying
    # what was observed, and a base64 blob in the daemon log and on the admin
    # Health pane is not that.
    if not caps.get("hello-v2-token-key"):
        return CheckResult(
            name, WARN,
            f"Talk reports {mode} signaling but publishes no "
            "hello-v2-token-key, so the client falls back to the v1 ticket — "
            "which does not expire and is never rotated, so a leaked one is a "
            "permanent credential for the bot's signaling identity",
            remedy=(
                "Upgrade Talk, or check that spreed.config.signaling."
                "hello-v2-token-key appears in /cloud/capabilities. Inbound "
                "signaling works on the v1 ticket meanwhile."
            ),
            scope=DEPLOYMENT,
        )

    return CheckResult(
        name, OK,
        f"Talk reports {mode} signaling and publishes a hello-v2 token key",
        scope=DEPLOYMENT,
    )


def _as_count(value) -> int:
    """A counter off a supervisor's ``stats()``, coerced and never raising."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    try:
        return max(0, int(value))
    except (ValueError, OverflowError):
        return 0


def check_signaling_watchers(config: "Config", probe: bool) -> CheckResult:
    """Every live room has a connected watcher, and no room is behind.

    **Four independent faults, deliberately not collapsed into a census.** A
    watcher can be down right now, never have been up at all, be up and
    relaying nothing, or be owed a fetch nobody is making — and only the first
    is visible from a socket count.

    **The rooms-behind count is the half that cannot be inferred from the
    others**, and it is why this check is not simply a watcher census. The
    reconciliation pass compares each room's ``lastMessage.id`` against its
    stored cursor and fetches only the rooms that are behind, so a signaling
    path that has silently stopped delivering still looks perfect from every
    other angle: the sockets are up, no reconnect is logged, and the messages
    arrive — late, by another route. A non-zero count is what says the event
    stream is not carrying the traffic.

    ``probe`` is accepted to satisfy the ``Check`` protocol and is unused: this
    reads in-process counters and makes no request.
    """
    name = "talk.signaling_watchers"
    skipped = _signaling_precondition(name, config)
    if skipped is not None:
        return skipped

    from .transport.talk import signaling as sig

    stats = sig.read_stats()
    if stats is None:
        # doctor also runs outside the daemon (the CLI), where the supervisor
        # lives in another process entirely. Reporting every watcher down there
        # would page an operator about a process that was never meant to have
        # any.
        return CheckResult(
            name, SKIP,
            "no signaling supervisor is running in this process",
            scope=DEPLOYMENT,
        )

    watchers = _as_count(stats.get("watchers"))
    connected = _as_count(stats.get("connected"))
    behind = _as_count(stats.get("rooms_behind"))
    stranded = _as_count(stats.get("stale_dirty"))
    # Type-guarded like the three counters beside it, and for a sharper reason:
    # `or []` on the *string* "abc123" iterates it into six single-character
    # tokens, each of which passes the filter, so the WARN would name six rooms
    # that do not exist.
    raw_disconnected = stats.get("disconnected")
    disconnected = [
        token for token in
        (raw_disconnected if isinstance(raw_disconnected, (list, tuple)) else [])
        if isinstance(token, str) and token
    ]
    raw_stuck = stats.get("never_connected")
    never_connected = [
        token for token in
        (raw_stuck if isinstance(raw_stuck, (list, tuple)) else [])
        if isinstance(token, str) and token
    ]

    findings = []
    # The count comparison stands on its own rather than behind the token
    # list, because a supervisor is free to report counters and no tokens — and
    # a watcher mid-reconnect is plausibly counted as not connected while
    # belonging on no "disconnected" list. Reading only the list there returns
    # OK with a detail saying "1 of 5 watchers connected", which is a check
    # contradicting itself in the one place it is meant to be authoritative.
    if connected < watchers:
        findings.append(f"{connected} of {watchers} watchers connected")
    if disconnected:
        findings.append(
            "disconnected: " + _overlay_list(disconnected)
        )
    # **Reported apart from `disconnected` rather than inside it** (ISSUE-416).
    # A watcher between reconnects is on that list for a second at a time and
    # is not a fault; one that has never once connected is a room nothing has
    # ever delivered for, and it reads identically to a healthy room on every
    # other number here. Collapsing the two is what made ISSUE-414 invisible
    # from outside for three investigations: the supervisor reported watchers
    # present, the reconciler was healthy, and one room was simply dark.
    if never_connected:
        findings.append(
            "never connected: " + _overlay_list(never_connected)
        )
    if behind:
        findings.append(
            f"{behind} room(s) were behind their cursor at the last "
            "reconciliation, so messages are arriving over the fallback fetch "
            "rather than over the event stream"
        )
    # The one failure no other counter can show. A room whose triggered fetch
    # raised keeps its dirty bit — deliberately, so the next event re-runs it
    # rather than coalescing into a fetch that already died — and until
    # something re-wakes the drain it is owed a fetch nobody is making. Its
    # watcher is connected, its socket is fine, and every other number here is
    # healthy, which is exactly why the supervisor counts it.
    if stranded:
        findings.append(
            f"{stranded} room(s) have been waiting on a triggered fetch for "
            "longer than one room_sync_interval, so a fetch failed and has "
            "not been retried"
        )

    if findings:
        return CheckResult(
            name, WARN, "; ".join(findings),
            remedy=(
                "Check talk.signaling_reachable and the daemon log for "
                "reconnect and error lines. A rooms-behind count that stays "
                "non-zero while every watcher reports connected means the "
                "server accepted the join and is relaying nothing. A room "
                "listed as never connected has been restarted and still could "
                "not reach a session, so look for what is refusing the join "
                "rather than for the socket."
            ),
            scope=DEPLOYMENT,
        )

    return CheckResult(
        name, OK,
        f"{connected} of {watchers} watchers connected, no room behind its "
        "cursor and none waiting on a failed fetch",
        scope=DEPLOYMENT,
    )


# ---------------------------------------------------------------------------
# The Nextcloud connection
#
# Severity rule: a FAIL is a configuration or account fault that will not fix
# itself; anything that may be an outage, a restart, maintenance mode or
# throttling is a WARN. Only a FAIL alerts, and the default alert route is Talk
# on this same Nextcloud, so an outage FAIL could not arrive and a nightly
# maintenance window would page every night.
#
# Details are built from outcomes and status codes only, never from
# `OcsError.message` or exception text: the server and httpx wrote those.
# ---------------------------------------------------------------------------

_NC_LOG_REMEDY = "See the nextcloud_connection_check line in the daemon log."

_NC_REMEDIES = {
    "unreachable": (
        "Check [nextcloud] url and that this host can reach it; inbound Talk "
        "and file sync are affected until it can."
    ),
    "slow": (
        "Nextcloud's brute-force protection may be throttling this host after "
        "failed logins; check the server's bruteforce_attempts table or wait, "
        "and check the app password."
    ),
    "rate_limited": "Wait and run the check again.",
    "server_error": (
        "The server or a proxy in front of it is failing, or Nextcloud is in "
        "maintenance mode."
    ),
    "auth_failed": (
        "Issue a new app password for the bot account and set it through the "
        "config editor's credentials, or the istota_nextcloud_app_password "
        "secret on the stack."
    ),
    "forbidden": "The account may be disabled, or the app password restricted.",
    "not_found": (
        "[nextcloud] url should be the server's base address, without "
        "/index.php or a path."
    ),
    "error": _NC_LOG_REMEDY,
    "wrong_account": (
        "Set [nextcloud] username (and [talk] bot_username) to the account id "
        "shown. Files, shares and room provisioning address the account by "
        "that id."
    ),
}

_NC_WARN_OUTCOMES = frozenset({"unreachable", "slow", "rate_limited", "server_error"})


def _nextcloud_url_problem(url: str) -> str:
    """The FAIL detail for a URL no request should be made to, or ""."""
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
        parts.port  # raises on an out-of-range or non-numeric port
    except ValueError:
        return "[nextcloud] url is not an http(s) URL"
    if parts.scheme not in ("http", "https") or not hostname:
        return "[nextcloud] url is not an http(s) URL"
    if "@" in parts.netloc:
        return "[nextcloud] url contains credentials"
    return ""


def _log_nextcloud_connection(outcome: str, http_status, ocs_status, exc) -> None:
    from istota.lib.unreachable import chain_class_names

    logger.warning(
        "nextcloud_connection_check outcome=%s http_status=%s ocs_status=%s chain=%s",
        outcome, http_status, ocs_status, ",".join(chain_class_names(exc)),
    )


def _failed_sign_in_detail(sign, host: str, username: str) -> str:
    from istota.lib.unreachable import unreachable_message
    from istota.nextcloud._http import DEFAULT_TIMEOUT

    outcome = sign.outcome
    if outcome == "unreachable":
        cause = sign.exc.__cause__ if sign.exc is not None else None
        reason = unreachable_message(host, exc=cause, seconds=DEFAULT_TIMEOUT)
        return reason.rstrip(".")
    if outcome == "slow":
        return (
            f"{host} accepted the connection and did not answer within "
            f"{DEFAULT_TIMEOUT:g} seconds"
        )
    if outcome == "rate_limited":
        return f"{host} rate-limited the check (HTTP 429)"
    if outcome == "server_error":
        return f"{host} answered HTTP {sign.http_status}"
    if outcome == "auth_failed":
        return f"{host} did not accept the credentials for {username}"
    if outcome == "forbidden":
        return f"{host} refused to show the account's details (HTTP 403)"
    if outcome == "not_found":
        return f"{host} has no OCS API at this address (HTTP 404)"
    if outcome == "wrong_account":
        return f"the credentials sign in as {sign.account_id}, not {username}"
    if sign.exc is None:
        return f"{host} returned no account id"
    return f"{host}: unexpected answer (HTTP {sign.http_status}, OCS {sign.ocs_status})"


def check_nextcloud_connection(config: "Config", probe: bool) -> CheckResult:
    """Does the bot's account sign in to Nextcloud, and as the account configured.

    Signs in before reading capabilities, so a bad password costs one failed
    login per run rather than two. The classification is
    `capabilities.sign_in`, the one the setup check uses.
    """
    from istota.lib.unreachable import host_of
    from istota.nextcloud import capabilities

    name = "nextcloud.connection"
    if not config.nextcloud_enabled:
        return CheckResult(name, SKIP, "no [nextcloud] url configured", scope=DEPLOYMENT)

    url = config.nextcloud.url
    username = config.nextcloud.username
    if not username:
        return CheckResult(
            name, FAIL, "[nextcloud] url is set but username is empty",
            remedy="Set [nextcloud] username to the bot account's Nextcloud user id.",
            scope=DEPLOYMENT,
        )
    url_problem = _nextcloud_url_problem(url)
    if url_problem:
        return CheckResult(
            name, FAIL, url_problem,
            remedy=(
                "Set [nextcloud] url to the server's base address, such as "
                "https://cloud.example.com, with no user name or password in "
                "it; the app password is a credential of its own."
            ),
            scope=DEPLOYMENT,
        )
    if not probe:
        return CheckResult(
            name, SKIP,
            "sign-in cannot be observed without a network request (probe disabled)",
            scope=DEPLOYMENT,
        )

    host = host_of(url)
    sign = capabilities.sign_in(config)
    if sign.outcome != "ok":
        _log_nextcloud_connection(sign.outcome, sign.http_status, sign.ocs_status, sign.exc)
        status = WARN if sign.outcome in _NC_WARN_OUTCOMES else FAIL
        return CheckResult(
            name, status, _failed_sign_in_detail(sign, host, username),
            remedy=_NC_REMEDIES.get(sign.outcome, _NC_LOG_REMEDY),
            scope=DEPLOYMENT,
        )

    account_id = sign.account_id
    talk_enabled = config.talk.enabled
    # Capabilities before the bot_username comparison: on a server with no
    # Talk, that mismatch is not the fault to report.
    caps = None
    try:
        caps = capabilities.fetch_capabilities(config)
    except Exception as exc:  # noqa: BLE001 — a check never raises
        _log_nextcloud_connection(
            "capabilities_failed",
            getattr(exc, "http_status", None), getattr(exc, "ocs_status", None), exc,
        )

    summary = capabilities.summarize(caps, sign.account) if caps is not None else None
    if talk_enabled and summary is not None and not summary["talk"]["available"]:
        return CheckResult(
            name, WARN,
            f"signed in as {account_id}; Talk is not installed on {host}",
            remedy="Install Talk on the server, or set [talk] enabled = false.",
            scope=DEPLOYMENT,
        )

    if talk_enabled and config.talk.bot_username != account_id:
        return CheckResult(
            name, FAIL,
            f"signed in as {account_id}; [talk] bot_username is {config.talk.bot_username}",
            remedy=(
                "Set [talk] bot_username to the account id shown. Talk "
                "identifies the bot's own messages and @mentions by that name, "
                "so group rooms in mention mode get no answer and the bot's own "
                "posts are recorded as a guest's turns."
            ),
            scope=DEPLOYMENT,
        )

    if summary is None:
        return CheckResult(
            name, WARN,
            f"signed in as {account_id}; could not read the server's capabilities",
            remedy=_NC_LOG_REMEDY,
            scope=DEPLOYMENT,
        )

    display_name = summary["account"]["display_name"]
    who = f"{account_id} ({display_name})" if display_name else account_id
    version = summary["server"]["version"] or "an unreported version"
    return CheckResult(
        name, OK, f"signed in as {who} on Nextcloud {version}", scope=DEPLOYMENT,
    )


# ---------------------------------------------------------------------------
# servarr.connection
#
# One result per configured arr app, through the skill's own `ArrClient`, so
# the check and the skill cannot disagree about what is reachable. Details are
# built from reason codes and status codes, never from the app's own text.
# ---------------------------------------------------------------------------

SERVARR_CHECK_NAME = "servarr.connection"

_SERVARR_LOG_REMEDY = "See the servarr_connection_check line in the daemon log."
_SERVARR_WARN_REASONS = frozenset({"connection_failed", "host_refused"})


def _servarr_remedy(app: str, reason: str, http_status) -> str:
    where = f"[servarr.apps.{app}] url"
    if reason == "unauthorized":
        return (f"The API key for {app} (the stack secret istota_servarr_{app}_api_key) is "
                f"wrong or was rotated; copy it again from {app}'s Settings > General > Security.")
    if reason == "connection_failed":
        return (f"{app} may be down, or a firewall between this host and it is dropping the "
                f"connection, such as a Docker host's DOCKER-USER allowlist.")
    if reason == "host_refused":
        return (f"{app}'s host resolves to a private address. If that is the app, grant "
                f"it with [private_hosts] \"<host>\" = [\"servarr\"].")
    if reason == "redirect_refused":
        return f"{where} answers with a redirect; set it to the address {app} serves on."
    if reason in ("not_found", "bad_response", "response_too_large"):
        return f"{where} does not answer like {app}; check it points at the app and its URL base."
    if reason == "api_error" and isinstance(http_status, int) and http_status >= 500:
        return f"{app} answered with a server error; check its own logs."
    return _SERVARR_LOG_REMEDY


def check_servarr_connection(
    config: "Config", probe: bool, *, transport=None, resolve=None,
) -> list[CheckResult]:
    """Does each configured arr app answer `system/status` with its key.

    Config problems FAIL with no request; under ``probe=False`` the rest
    SKIP. One ``GET`` per app, never retried. An app that is down WARNs, since
    that is not an istota misconfiguration; a wrong key or an app older than
    the skill supports FAILs. ``transport`` and ``resolve`` are test seams.
    """
    from istota.config import SERVARR_APPS
    from istota.skills.servarr.apps import display_url
    from istota.skills.servarr.client import ArrClient, ServarrError, config_problem

    servarr = config.servarr
    apps = [app for app in SERVARR_APPS
            if app in servarr.apps or app in servarr.incomplete_apps]
    if not apps:
        return [CheckResult(SERVARR_CHECK_NAME, SKIP, "no [servarr.apps] configured",
                            scope=DEPLOYMENT)]

    results: list[CheckResult] = []
    for app in apps:
        name = f"{SERVARR_CHECK_NAME}.{app}"
        connection = servarr.apps.get(app)
        if connection is None and app in servarr.keyless_apps and (
            markers := _non_daemon_env_markers()
        ):
            # The key is in the daemon's environment, which a task or a cron
            # command shell never holds, so its absence here is no verdict
            # (`security.skill_model_credential.value`'s rule).
            results.append(CheckResult(
                name, SKIP,
                f"[servarr.apps.{app}] has no API key in this process, which carries "
                f"{', '.join(markers)}, so its environment is not the daemon's and "
                f"the key is not visible from here",
                remedy=("Run the check in the daemon's environment (on the VM, "
                        "`istota doctor`), or read it from the admin dashboard's "
                        "Health pane."),
                scope=DEPLOYMENT,
            ))
            continue
        if connection is None:
            results.append(CheckResult(
                name, FAIL, f"[servarr.apps.{app}] has no url or no API key, so the skill "
                            f"ignores it",
                remedy=(f"Set url in [servarr.apps.{app}] and the key in the stack secret "
                        f"istota_servarr_{app}_api_key, or remove the table."),
                scope=DEPLOYMENT,
            ))
            continue
        problem = config_problem(app, connection.url, servarr.private_hosts)
        if problem:
            results.append(CheckResult(
                name, FAIL, problem,
                remedy=(f"Set [servarr.apps.{app}] url to the app's address, such as "
                        f"https://{app}.example.com, with no user name, password or query; "
                        f"plain HTTP or a private address needs "
                        f"[private_hosts] \"<host>\" = [\"servarr\"]."),
                scope=DEPLOYMENT,
            ))
            continue
        shown = display_url(connection.url)
        if not probe:
            results.append(CheckResult(
                name, SKIP,
                f"{app} at {shown}: not asked (probe disabled)", scope=DEPLOYMENT,
            ))
            continue

        client = ArrClient(app=app, base_url=connection.url, api_key=connection.api_key,
                           private_hosts=servarr.private_hosts, transport=transport,
                           resolve=resolve)
        try:
            client.system_status(retry=False)
        except ServarrError as exc:
            http_status = exc.extra.get("http_status")
            logger.warning("servarr_connection_check app=%s reason=%s http_status=%s",
                           app, exc.reason, http_status)
            if exc.reason == "unsupported_version":
                detail = (f"{app} at {shown}: version {exc.extra.get('version')} is older "
                          f"than {exc.extra.get('minimum')}")
                remedy = (f"Upgrade {app} to version {exc.extra.get('minimum')} or newer; "
                          f"the skill's requests assume it.")
            else:
                detail = f"{app} at {shown}: {exc.reason}"
                if http_status is not None:
                    detail += f" (HTTP {http_status})"
                remedy = _servarr_remedy(app, exc.reason, http_status)
            warn = exc.reason in _SERVARR_WARN_REASONS or (
                exc.reason == "api_error" and isinstance(http_status, int) and http_status >= 500
            )
            results.append(CheckResult(name, WARN if warn else FAIL, detail, remedy=remedy,
                                       scope=DEPLOYMENT))
            continue
        except Exception as exc:  # noqa: BLE001 — a check never raises
            logger.warning("servarr_connection_check app=%s reason=error class=%s",
                           app, type(exc).__name__)
            results.append(CheckResult(name, FAIL, f"{app} at {shown}: unexpected error",
                                       remedy=_SERVARR_LOG_REMEDY, scope=DEPLOYMENT))
            continue
        finally:
            client.close()
        results.append(CheckResult(name, OK, f"{app} {client.version} at {shown}",
                                   scope=DEPLOYMENT))
    return results


# ---------------------------------------------------------------------------
# The registry
# ---------------------------------------------------------------------------


def check_sms_common(config: "Config", probe: bool) -> CheckResult:
    """Local SMS readiness without a provider or carrier network claim."""
    if not config.sms.enabled:
        return CheckResult("sms.common", SKIP, "[sms] enabled = false")

    from .config import is_loopback_hostname, sms_config_errors

    errors = [
        error for error in sms_config_errors(config)
        if "provider block" not in error
    ]
    if errors:
        return CheckResult(
            "sms.common",
            FAIL,
            "; ".join(errors),
            remedy="Correct the local [sms] values and reload the configuration.",
        )
    if is_loopback_hostname(config.site.link_hostname):
        return CheckResult(
            "sms.common",
            WARN,
            f"SMS is on and this install is served at {config.site.link_hostname} alone, where no provider "
            "can call it: texts go out, and received texts and delivery reports never arrive",
            remedy="Give the install a public address with `istota-stack public-address`.",
        )
    return CheckResult(
        "sms.common",
        OK,
        f"local configuration is ready with {config.sms.provider} active",
    )


def _check_sms_provider(config: "Config", provider: str) -> CheckResult:
    from .config import sms_provider_has_values, sms_provider_missing_fields

    name = f"sms.{provider}"
    has_values = sms_provider_has_values(config, provider)
    missing = sms_provider_missing_fields(config, provider)
    if not has_values:
        return CheckResult(name, SKIP, f"[{name}] is not configured")
    if missing:
        return CheckResult(
            name,
            FAIL,
            "provider block is incomplete; missing " + ", ".join(missing),
            remedy=f"Complete [{name}] or clear every value in that block.",
        )
    role = (
        "active"
        if config.sms.enabled and config.sms.provider == provider
        else "callback-only"
    )
    return CheckResult(
        name,
        OK,
        f"local {role} adapter configuration is complete; provider reachability "
        "and handset delivery were not tested",
    )


def check_sms_twilio(config: "Config", probe: bool) -> CheckResult:
    return _check_sms_provider(config, "twilio")


def check_sms_telnyx(config: "Config", probe: bool) -> CheckResult:
    return _check_sms_provider(config, "telnyx")


def check_whatsapp_common(config: "Config", probe: bool) -> CheckResult:
    """Local WhatsApp readiness, with no claim about Meta's account state.

    Everything this can answer is in the config file. Whether the token is
    still valid, whether the WABA is subscribed to `messages`, whether the
    number's quality is restricted and whether the template is approved,
    paused or reclassified are all Meta account state, and only the opt-in
    live check may ask about them. Saying "ready" here means the deployment is
    correctly configured, not that a message will send.

    Nothing here renders a value: the three secrets are named when missing and
    never shown, and the business phone number is not printed at all — a
    `CheckResult` reaches the boot log and the admin Health pane.

    **The credential arms are the active adapter's, not Meta's.** Reading the
    Cloud three unconditionally was a defect the `baileys` default made
    reachable rather than a deferral: with none of them set the check WARNed
    for ever about credentials that adapter does not use, and with *one or two*
    set — a deployment migrating off Cloud, or a stale `secrets.env` entry
    still arriving through the `ISTOTA_WHATSAPP_*` overrides — the partial-set
    arm below returned FAIL, so `istota doctor` exited 1 and the hourly sweep
    alerted every admin about an adapter nothing was running. An adapter that
    declares no credential fields reports neither.
    """
    if not config.whatsapp.enabled:
        return CheckResult("whatsapp.common", SKIP, "[whatsapp] enabled = false")

    from .config import (
        whatsapp_provider_missing_fields,
        whatsapp_structural_config_errors,
    )
    from .config import _WHATSAPP_PROVIDER_FIELDS

    provider = config.whatsapp.provider
    declared = _WHATSAPP_PROVIDER_FIELDS.get(provider, ())
    structural = whatsapp_structural_config_errors(config)
    missing = whatsapp_provider_missing_fields(config, provider)
    credential_remedy = (
        "The three credentials travel through ISTOTA_WHATSAPP_ACCESS_TOKEN, "
        "ISTOTA_WHATSAPP_APP_SECRET and ISTOTA_WHATSAPP_VERIFY_TOKEN; a shell "
        "that has not sourced the deployment's environment file sees none of "
        "them."
    )
    if structural or (missing and len(missing) < len(declared)):
        errors = list(structural)
        if missing:
            errors.append("missing credentials: " + ", ".join(missing))
        return CheckResult(
            "whatsapp.common",
            FAIL,
            "; ".join(errors),
            remedy=(
                "Correct the local [whatsapp] values and reload the "
                "configuration. " + credential_remedy
            ),
        )
    if missing:
        # All three absent is the shape the Ansible role renders on purpose:
        # `config.toml` carries no secret and `secrets.env` delivers them to
        # the units through `EnvironmentFile=`. An operator running `istota
        # doctor` from their own shell is therefore reading an environment
        # the daemon has and they do not, so a FAIL here would report a
        # working deployment as broken — the shape `.claude/rules/doctor.md`
        # records correcting twice. A partially-filled set above is a real
        # mistake and still fails: no delivery mechanism supplies one of three.
        return CheckResult(
            "whatsapp.common",
            WARN,
            "no WhatsApp credentials are visible to this process; the "
            "deployment may still hold them",
            remedy=credential_remedy,
        )

    if provider != "whatsapp_cloud":
        # Every sentence below is a Meta fact — the billing policy, the quota
        # month's calendar, the monthly cap and the template — and none of them
        # governs a send this deployment will make. Rendering them under another
        # adapter states four things that are not true about it.
        return CheckResult(
            "whatsapp.common",
            OK,
            f"local configuration is ready for the {provider} adapter",
        )

    cloud = config.whatsapp.cloud
    detail = (
        f"local configuration is ready under {cloud.billing_policy}; "
        f"quota month in {cloud.business_timezone}"
    )
    if cloud.billing_policy == "free_guard":
        detail += (
            f", at most {cloud.monthly_service_attempt_limit} service "
            "attempts a month and no templates"
        )
    template = cloud.proactive_template
    if template.enabled:
        # Configured state only. Meta owns approval, pause and category, so a
        # word like "approved" here would be a claim this check cannot make.
        detail += (
            f"; proactive template {template.name} ({template.language}) is "
            "configured — its Meta status was not read"
        )
    else:
        detail += "; no proactive template configured"
    return CheckResult("whatsapp.common", OK, detail)


def _whatsapp_template_attempts(conn, month: str) -> int:
    """Claimed template rows in ``month``, for reporting and nothing else.

    Not in `outbound` beside its service sibling, because nothing there reads
    it: the cap bounds service attempts alone, so this number gates no send and
    exists only so an operator can see the volume of the one path that no local
    ceiling bounds.
    """
    return conn.execute(
        "SELECT COUNT(*) FROM sent_whatsapp WHERE send_kind = 'template' "
        "AND quota_month = ? AND claimed_at IS NOT NULL",
        (month,),
    ).fetchone()[0]


def check_whatsapp_billing(config: "Config", probe: bool) -> CheckResult:
    """Whether the billable circuit is open, and what this month has spent.

    Two facts that live in the database rather than the config file, and that
    a `whatsapp.common` reading `ready` says nothing about — an open circuit
    refuses every send on a deployment whose configuration is perfect. The
    surface is silent in that state by design, so something has to say so out
    loud; the notification the circuit raises is one push at the moment it
    trips, and this is what still answers a week later.

    `WARN`, not `FAIL`: the circuit is the guard working, not a broken
    install, and `istota doctor` exiting 1 over a deliberate protective trip
    would train an operator to ignore the exit status.

    Reads the database and spawns nothing, so it is safe under `probe=False`.
    It reads through `sqlite_util.connect_read_only` and refuses a database
    that is not there rather than opening one: a diagnostic that creates a
    zero-byte file leaves behind exactly the state `check_framework_db` later
    reports as corruption. Never raises — a ledger it cannot read is reported
    as unanswered rather than as a closed circuit, since a reader must not
    call a boundary open on a question it could not settle.
    """
    name = "whatsapp.billing"
    if not config.whatsapp.enabled:
        return CheckResult(name, SKIP, "[whatsapp] enabled = false")
    if config.whatsapp.provider != "whatsapp_cloud":
        # Every sentence this check can produce is a Meta fact — the circuit,
        # the quota month's calendar, the monthly attempt cap — and none of
        # them governs a send another adapter makes. It reported "circuit
        # closed; N service attempts of at most 900" on a deployment where
        # nothing is metered and there is no cap, which is four claims that
        # are not true about it. `check_whatsapp_common` draws the same line
        # two arms up and for the same reason.
        return CheckResult(
            name, SKIP,
            f"the {config.whatsapp.provider} adapter is not metered, so there "
            "is no billable circuit and no monthly cap",
        )

    import sqlite3

    from . import db as _db
    from .transport.whatsapp.outbound import (
        attempt_limit,
        service_attempts_used,
        quota_month,
    )

    month = quota_month(config)
    db_path = Path(config.db_path)
    if not db_path.exists():
        # `check_framework_db` already reports the absence and owns its remedy.
        return CheckResult(name, SKIP, f"{db_path} does not exist")
    unreadable = CheckResult(
        name, WARN,
        "the WhatsApp ledger could not be read, so the billable circuit was "
        "not established",
        remedy=(
            "Check that the framework database is readable and migrated "
            "(`istota init`)."
        ),
    )
    conn = None
    try:
        conn = sqlite_util.connect_read_only(db_path)
        # `connect_read_only` takes no `row_factory` argument and leaves the
        # default tuple rows, while `whatsapp_billing_block` reads its row by
        # column name — the two other readers here happen not to, which is why
        # the omission passes as far as the first non-empty runtime row.
        conn.row_factory = sqlite3.Row
    except Exception:
        return unreadable
    # Two reads, two `try` blocks, because they fail for different reasons and
    # only one of them may ever be lost: a missing `sent_whatsapp` column must
    # not be reported as "the circuit is unknown", which is the alarming half,
    # when the circuit was read and is shut.
    try:
        block = _db.whatsapp_billing_block(conn)
    except Exception:
        conn.close()
        return unreadable
    try:
        used = service_attempts_used(conn, month)
        templates = _whatsapp_template_attempts(conn, month)
    except Exception:
        used = templates = None
    finally:
        conn.close()

    limit = attempt_limit(config)
    if used is None:
        spend = f"this month's attempts in {month} could not be counted"
    else:
        spend = f"{used} service attempts in {month}"
        spend += f" of at most {limit}" if limit else " with no local cap"
        if templates:
            # Reported because it is the one unbounded money path here: the cap
            # is named for service attempts and counts only those, so a paid
            # deployment's template volume is visible nowhere else.
            spend += f", plus {templates} template attempts, which the cap does not bound"
    if block is None:
        if used is not None and limit and used >= limit:
            # The terminal state of the cap, and it is silent everywhere else:
            # `is_whatsapp_configured` answers False from here, so the
            # heartbeat skips the surface without writing an alert, and only a
            # *task*-driven send still reaches `_claim` to record
            # `budget_exhausted`. Reporting `OK` at 900 of 900 would leave a
            # dead surface, an empty inbox and a green check.
            return CheckResult(
                name, WARN,
                f"the monthly attempt cap is spent; {spend}",
                remedy=(
                    "WhatsApp sends resume when the WABA month turns over in "
                    f"{config.whatsapp.cloud.business_timezone}. Raise [whatsapp.cloud] "
                    "monthly_service_attempt_limit only after checking what "
                    "Meta's own allowance has left."
                ),
            )
        return CheckResult(name, OK, f"circuit closed; {spend}")

    # The message id is fingerprinted, not printed: a `CheckResult` reaches the
    # boot log and the admin Health pane, and the id names a private
    # conversation. `istota whatsapp billing-status` prints it in full.
    from .transport.whatsapp import message_fingerprint

    opened = (
        f"the billable circuit opened at {block.billing_blocked_at} "
        f"(message {message_fingerprint(block.billing_message_id)})"
    )
    if config.whatsapp.cloud.billing_policy != "free_guard":
        # Switching to `allow_paid` is one of the two documented ways to clear
        # the circuit, so tripped-then-switched is a reachable state — and in
        # it nothing reads the row: both `outbound._gate` and
        # `is_whatsapp_configured` guard the block read on `free_guard`. A WARN
        # here would be permanent, would assert a refusal that does not happen,
        # and would prescribe the remedy already applied.
        return CheckResult(
            name, OK,
            f"{opened}, and is not enforced under {config.whatsapp.cloud.billing_policy}; "
            f"{spend}",
        )
    return CheckResult(
        name, WARN,
        f"{opened}; every WhatsApp send is refused. {spend}",
        remedy=(
            "Read `istota whatsapp billing-status` for the Meta message id, "
            "check the Meta billing page, then run `istota whatsapp "
            'billing-unblock`, or set [whatsapp.cloud] billing_policy = '
            '"allow_paid" to accept charges.'
        ),
    )


def check_whatsapp_media_staging(config: "Config", probe: bool) -> CheckResult:
    """Whether the inbound-image staging directory is private, and empty.

    An inbound photo lands here between the fetch and the copy into the
    sender's own workspace, and the steady state is an **empty** directory:
    every staged file is unlinked the moment it has been consumed or dropped,
    and the sweep runs whenever either adapter touches the directory. So what
    this reports is two different things at once — that the directory is one
    only this account can read, and that nothing has been left standing in it.

    **Gated on `[whatsapp] enabled` alone, and not on the provider**, which is
    where it departs from the three checks below it. Both adapters stage: the
    sidecar downloads on the Baileys path because it holds the decryption
    keys, and the daemon downloads in the webhook route on the Cloud path
    because Meta's media endpoint needs the access token. A
    `_baileys_precondition` here would report nothing at all about a Cloud
    deployment that fetches attacker-supplied bytes onto this filesystem.

    **An absent directory is `OK`, which is the other departure.**
    `whatsapp.baileys_session` WARNs on one because a deployment with no
    paired session cannot work; this one is made on the first image and its
    absence means only that none has arrived yet.

    Orphans are a **loss rather than clutter**, which is why they are reported
    at all: a staged file nothing consumed is a photograph somebody sent that
    nobody answered. The window is `media.MEDIA_ORPHAN_SECONDS` read from the
    module rather than restated, on `whatsapp.pairing_relay`'s rule — a second
    copy here would let this pass while the sweep disagreed.

    **Survey only, never repair**, which is `whatsapp.baileys_session`'s rule
    and matters more here than there: the repair available on this directory
    is `prune_media_dir`, which *deletes*. A diagnostic that swept would clear
    the orphans it is reporting, so the hourly sweep would observe each loss
    exactly once and the next run would say the directory was clean. It does
    not call `ensure_media_dir` either, for the reason the session check does
    not: a check must not make the thing it reports on.

    It `lstat`s and lists, and **opens nothing**. The contents are other
    people's photographs, and no arm here needs a byte of one.

    Spawns nothing, so it is safe under `probe=False`, and it writes nothing.
    """
    name = "whatsapp.media_staging"
    if not config.whatsapp.enabled:
        return CheckResult(
            name, SKIP, "[whatsapp] enabled = false", scope=DEPLOYMENT,
        )

    from .transport.whatsapp import media as media_rules

    try:
        path = media_rules.default_media_dir(config)
    except (OSError, ValueError, RuntimeError) as exc:
        # **Defensive, and today unreachable.** `default_media_dir` is a pure
        # join with no `expanduser` and no `resolve`, unlike
        # `default_session_dir`, which has a configured-path arm and can raise
        # all three. What actually carries a bad `db_path` here is the `lstat`
        # handler below, which is where the null-byte case lands. The guard
        # stays because this runs on the daemon's boot path and the callee is
        # one config key away from growing the same arm its sibling has; the
        # comment says so rather than claiming a mechanism that is absent.
        return CheckResult(
            name, WARN,
            f"the WhatsApp media staging directory could not be resolved "
            f"({type(exc).__name__}), so it was not examined",
            remedy=(
                "Correct `db_path`; the staging directory is derived from its "
                "parent and has no setting of its own."
            ),
            scope=DEPLOYMENT,
        )

    try:
        info = path.lstat()
    except FileNotFoundError:
        return CheckResult(
            name, OK,
            f"no WhatsApp image is staged ({path} does not exist, which is "
            "where an inbound photo lands before it is copied into the "
            "sender's workspace)",
            scope=DEPLOYMENT,
        )
    except (OSError, ValueError) as exc:
        return CheckResult(
            name, WARN,
            f"{path} could not be read ({type(exc).__name__}), so the WhatsApp "
            "media staging directory's permissions were not established",
            remedy=f"Check the ownership and mode of {path}.",
            scope=DEPLOYMENT,
        )

    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        # A symlink is the one that matters, and `lstat` is what sees it: the
        # staged writes are `O_NOFOLLOW`, so a link standing here is not what
        # either adapter writes to — it is something else wearing the name,
        # and every image is refused while it stands.
        return CheckResult(
            name, FAIL,
            f"{path} is not a directory, so no inbound WhatsApp image can be "
            "staged",
            remedy=(
                f"Remove {path}. The Baileys bridge recreates it at its next "
                "start and the Cloud route at the next inbound image, 0700."
            ),
            scope=DEPLOYMENT,
        )
    # Root is exempt for `whatsapp.baileys_session`'s reason: `sudo istota
    # doctor` is an ordinary invocation, and there `geteuid()` is 0 while the
    # directory belongs to the daemon's account.
    if os.geteuid() != 0 and info.st_uid != os.geteuid():
        return CheckResult(
            name, FAIL,
            f"{path} is owned by uid {info.st_uid} and this process runs as "
            f"{os.geteuid()}; inbound WhatsApp photographs are staged into "
            "another account's directory",
            remedy=(
                f"Give {path} back to the account the istota daemon runs as, "
                "or remove it and let the next start recreate it."
            ),
            scope=DEPLOYMENT,
        )
    mode = stat.S_IMODE(info.st_mode)
    if mode != media_rules.MEDIA_DIR_MODE:
        return CheckResult(
            name, FAIL,
            f"{path} is {mode:04o}, not "
            f"{media_rules.MEDIA_DIR_MODE:04o}; inbound WhatsApp photographs "
            "are readable by another account while they are staged",
            remedy=f"Run `chmod {media_rules.MEDIA_DIR_MODE:04o} {path}`.",
            scope=DEPLOYMENT,
        )

    now = time.time()
    staged = 0
    orphans = 0
    oldest = 0.0
    try:
        entries = list(path.iterdir())
    except (OSError, ValueError) as exc:
        return CheckResult(
            name, WARN,
            f"{path} is {mode:04o} and private to this account, but its "
            "contents "
            f"could not be listed ({type(exc).__name__}), so nothing is known "
            "about what is staged in it",
            remedy=f"Check the mode and ownership of {path}.",
            scope=DEPLOYMENT,
        )
    for entry in entries:
        try:
            entry_info = entry.lstat()
        except (OSError, ValueError):
            continue
        if not stat.S_ISREG(entry_info.st_mode):
            continue
        staged += 1
        age = now - entry_info.st_mtime
        if age > media_rules.MEDIA_ORPHAN_SECONDS:
            orphans += 1
            oldest = max(oldest, age)

    if orphans:
        return CheckResult(
            name, WARN,
            f"{orphans} staged WhatsApp image(s) in {path} are older than "
            f"{_duration(media_rules.MEDIA_ORPHAN_SECONDS)}, the oldest by "
            f"{_duration(oldest)}; each one is a photograph somebody sent that "
            "nobody answered",
            remedy=(
                "Both adapters sweep the directory whenever they touch it, so "
                "these clear themselves on the next inbound image. Standing "
                "orphans mean messages are failing after the fetch — read the "
                "log for `whatsapp.media`."
            ),
            scope=DEPLOYMENT,
        )
    # **Under root the ownership arm above was skipped, and this says so
    # rather than reporting a question it did not ask.** `ensure_media_dir`
    # carries no root exemption — it raises `PermissionError` on a foreign
    # uid, `start_baileys_bridge` catches that and returns False — so a
    # directory belonging to another account is the whole WhatsApp surface
    # down while `sudo istota doctor` would otherwise print an unqualified OK.
    # The exemption itself stays, for `whatsapp.baileys_session`'s reason:
    # under root `geteuid()` is 0 while the directory belongs to the daemon's
    # account, so the comparison has no true answer to give.
    owner = (
        "private to this account" if os.geteuid() != 0
        else f"owned by uid {info.st_uid}, which this run did not check "
             "against the daemon's account"
    )
    if staged:
        return CheckResult(
            name, OK,
            f"{path} is {mode:04o} and {owner}, and {staged} WhatsApp "
            "image(s) are staged in it and still inside the consume window",
            scope=DEPLOYMENT,
        )
    return CheckResult(
        name, OK,
        f"{path} is {mode:04o} and {owner}, and empty, which is where an "
        "inbound WhatsApp photograph lands before it is copied into the "
        "sender's workspace",
        scope=DEPLOYMENT,
    )


def check_whatsapp_gif_decoder(config: "Config", probe: bool) -> CheckResult:
    """Whether a GIF sent on Baileys can be shown to the model (ISSUE-647).

    A GIF arrives as an MP4 and is decoded into one still by a child that
    needs PyAV and Pillow. PyAV ships with the `whisper` extra rather than the
    base install, so a deployment without it answers every GIF as an
    unsupported message; this says so rather than leaving it to be found from
    a user's complaint. Asked with `find_spec` and never an import, the vault
    check's rule, so the daemon does not load the decoder. Cloud has no GIF
    flag to admit one by, so it is skipped there. Spawns nothing.
    """
    name = "whatsapp.gif_decoder"
    if not config.whatsapp.enabled:
        return CheckResult(name, SKIP, "[whatsapp] enabled = false", scope=DEPLOYMENT)
    if config.whatsapp.provider != "baileys":
        return CheckResult(
            name, SKIP,
            f"[whatsapp] provider = \"{config.whatsapp.provider}\", which marks "
            "no GIF, so a GIF there is an unsupported video",
            scope=DEPLOYMENT,
        )
    missing = []
    for module in ("av", "PIL"):
        try:
            if importlib.util.find_spec(module) is None:
                missing.append(module)
        except Exception:  # noqa: BLE001 - a check never raises
            missing.append(module)
    if not missing:
        return CheckResult(
            name, OK, "PyAV and Pillow are installed, so a GIF is shown as a "
            "still of its frames", scope=DEPLOYMENT,
        )
    return CheckResult(
        name, WARN,
        f"{' and '.join(missing)} not installed, so every GIF gets the "
        "unsupported-message answer",
        remedy=(
            "Install the `whisper` extra (it brings PyAV), or accept that GIFs "
            "are not shown."
        ),
        scope=DEPLOYMENT,
    )


def _baileys_precondition(name: str, config: "Config") -> "CheckResult | None":
    """The two skips both Baileys checks share, or ``None`` to carry on."""
    if not config.whatsapp.enabled:
        return CheckResult(name, SKIP, "[whatsapp] enabled = false", scope=DEPLOYMENT)
    if config.whatsapp.provider != "baileys":
        return CheckResult(
            name, SKIP,
            f"[whatsapp] provider = \"{config.whatsapp.provider}\", which "
            "keeps no paired session",
            scope=DEPLOYMENT,
        )
    return None


def check_whatsapp_baileys_bridge(config: "Config", probe: bool) -> CheckResult:
    """Whether the sidecar is connected, and whether the session is alive.

    The other half of the unlink edge case. A permanent `fatal` refuses every
    send definitely and raises one alert at the moment it happens; this is
    what still answers a week later, and it is also the only place a *dropped*
    link, a run of malformed lines or a queue nothing is draining is visible
    at all — none of those raises anything.

    Reads in-process counters and makes no request, so `probe` is unused and
    it is safe under `probe=False`. **It deliberately does not connect to the
    socket**: the bridge holds one negotiated connection at a time, and a
    connect that sends no `hello` is a rejected connection counted against the
    thing being diagnosed.

    `SKIP` in a process with no bridge, which is `talk.signaling_watchers`'
    rule and is here for its reason: on the Ansible shape the scheduler and
    the web app are separate units, the bridge lives in the scheduler, and
    reporting it down from the web process or from an operator's own shell
    would page somebody about a process that was never meant to have one. The
    cost is real and is stated rather than hidden — `istota doctor` from a
    terminal cannot answer this question, and the authoritative surfaces are
    the boot run and the hourly sweep, which run inside the daemon and which the
    admin pane shows.
    """
    name = "whatsapp.baileys_bridge"
    skipped = _baileys_precondition(name, config)
    if skipped is not None:
        return skipped

    from .transport.whatsapp.baileys_bridge import shipped_library_version

    result = _baileys_bridge_status(name)
    # `[whatsapp.baileys] library_version` against the pin needs no bridge, so
    # it answers from an operator's shell too. It never replaces a FAIL: since
    # the image carries the pin (#1010) it is live on the stack, and a WARN
    # there would keep an outage from the hourly sweep's alert.
    wanted = (config.whatsapp.baileys.library_version or "").strip()
    shipped = shipped_library_version()
    if not (wanted and shipped and wanted != shipped):
        return result
    mismatch = (f"[whatsapp.baileys] library_version is {wanted} and the "
                f"sidecar in this tree pins {shipped}")
    mismatch_remedy = (
        "Either clear library_version, or bring the two into line — the "
        "sidecar's own package.json is what a build installs, so the "
        "configured value is a statement about which it should be."
    )
    if result.status in (FAIL, WARN):
        return CheckResult(
            name, result.status, f"{result.detail}; also, {mismatch}",
            remedy=f"{result.remedy} {mismatch_remedy}".strip(),
            scope=DEPLOYMENT,
        )
    return CheckResult(name, WARN, mismatch, remedy=mismatch_remedy, scope=DEPLOYMENT)


def _baileys_bridge_status(name: str) -> CheckResult:
    """`whatsapp.baileys_bridge` from the in-process bridge's status alone."""
    from .transport.whatsapp.baileys_bridge import read_status

    status = read_status()
    if status is None:
        return CheckResult(
            name, SKIP,
            "no WhatsApp sidecar bridge is running in this process",
            scope=DEPLOYMENT,
        )

    replaced = _as_count(status.get("connection_replaced_recent"))
    if (
        status.get("fatal_is_permanent")
        and status.get("fatal_reason") == "connection_replaced"
    ):
        # **Ahead of the unlink arm, whose remedy is wrong here** (ISSUE-553).
        # The device is still linked; another client holds the credential and
        # was there on every probe. The remedy is the give-up alert's own text.
        from .transport.whatsapp.baileys_runtime import REPLACED_GIVE_UP_REMEDY

        return CheckResult(
            name, FAIL,
            "another client is using this WhatsApp session: WhatsApp replaced "
            f"the connection {replaced} times and the other client was still "
            "there on every retry, so the sidecar has stopped trying and every "
            "send is refused until the session is re-paired.",
            remedy=REPLACED_GIVE_UP_REMEDY,
            scope=DEPLOYMENT,
        )
    if (
        status.get("fatal_is_permanent")
        and status.get("fatal_reason") == "credential_unreadable"
    ):
        # Not the unlink arm (ISSUE-552): the device is linked and the local
        # credential cannot be read. The remedy is the alert's own text.
        from .transport.whatsapp.baileys_runtime import (
            CREDENTIAL_UNREADABLE_REMEDY,
        )

        return CheckResult(
            name, FAIL,
            "the saved WhatsApp credential cannot be read, so the sidecar "
            "opens nothing and every send is refused.",
            remedy=CREDENTIAL_UNREADABLE_REMEDY,
            scope=DEPLOYMENT,
        )
    if status.get("fatal_is_permanent"):
        # Bounded through the same slug the alert body uses, and for the same
        # reason: the reason comes from the sidecar, a `CheckResult` is
        # rendered into the boot log and the admin Health pane, and a Baileys
        # error string is one of the places a number turns up.
        from istota.notifications.resolvers.task_alert import _slug

        from .transport.whatsapp.baileys_runtime import RE_PAIR_STEPS

        fatal = _slug(status.get("fatal_reason"), fallback="unknown")
        # **The one condition with no other surface** (ISSUE-501). The sidecar
        # spaces out the doomed logins of an unlinked session on a ladder it
        # keeps in a file inside the session directory; where that file can be
        # neither read nor written the ladder cannot advance, and the
        # deployment retries at its supervisor's own interval — roughly 2,880
        # real logins a day against an account WhatsApp has already unlinked,
        # which is the behaviour accounts get banned for. It reads from here
        # exactly like a deployment backing off correctly, and the sidecar's
        # own warning about it is appended to a log file *inside* the
        # directory that cannot be written. So it is said here, on the arm an
        # operator already reads, rather than in a second check: the action is
        # the same re-pair either way, with one more thing to fix first.
        # **The condition, not a guessed cause.** The payload is a bare
        # boolean, so what the daemon has observed is that the run could not be
        # recorded and nothing about why. Naming the directory's permissions
        # was wrong for one of the three shapes that set it — an unreadable
        # file in a perfectly writable directory, where the write lands on
        # every cycle — and `.claude/rules/doctor.md` puts the rule for this
        # arm plainly: a check must not assert something it did not observe.
        unrecorded = (
            " Its backoff is not being recorded, so the session is being "
            "retried far more often than it should be — `logout-backoff.json` "
            "in the session directory cannot be written, or cannot be read "
            "back afterwards."
            if status.get("fatal_run_unrecorded") else ""
        )
        return CheckResult(
            name, FAIL,
            f"the WhatsApp session ended ({fatal}); every send is "
            f"refused until it is paired again.{unrecorded}",
            remedy=(
                # **`--reset`, because a bare `pair` cannot resolve this
                # state** (ISSUE-496). The credential on disk names a device
                # WhatsApp has unlinked and `useMultiFileAuthState` reads it
                # as a registered account, so every start attempts a login and
                # no code is ever offered. This remedy named the one command
                # that could not work.
                RE_PAIR_STEPS
                + (
                    " Check why first: the session directory is full or "
                    "read-only, or `logout-backoff.json` itself is a "
                    "directory, is owned by another account, or has a mode "
                    "the sidecar cannot read. A re-pair that leaves that file "
                    "unreadable or unwritable keeps the same retry rate."
                    if status.get("fatal_run_unrecorded") else ""
                )
            ),
            scope=DEPLOYMENT,
        )

    counters = (
        f"{_as_count(status.get('inbound_applied'))} inbound applied, "
        f"{_as_count(status.get('restarts'))} sidecar restarts, "
        f"{_as_count(status.get('malformed_lines'))} malformed lines, "
        f"{_as_count(status.get('dropped_events'))} dropped, "
        f"{_as_count(status.get('failed_events'))} unwritten, "
        f"{_as_count(status.get('rejected_connections'))} refused connections"
    )
    if not status.get("listening"):
        return CheckResult(
            name, FAIL,
            f"the bridge is not listening on its socket; {counters}",
            remedy=(
                "Check the daemon log for `whatsapp.baileys.start_failed` and "
                "that nothing else holds "
                f"{status.get('socket_path') or 'the socket path'}."
            ),
            scope=DEPLOYMENT,
        )
    pairing = status.get("pairing_state")
    if isinstance(pairing, str) and pairing:
        # **Ahead of the `connected` and `ready` arms, and that position is the
        # arm's main job.** Mid-window a disconnected, unpaired sidecar is
        # exactly what the sequence asked for — it sent the frame that stopped
        # it — so those two would report the expected state as a fault, with a
        # remedy ("check the sidecar process is running") that is wrong for it.
        # Behind `listening`, because a bridge with no socket can pair nothing.
        return _baileys_pairing_window(name, pairing, status, counters)
    if status.get("connection_replaced_latched") and not status.get("ready"):
        # A single 440 never reaches here: the sidecar latches at five inside
        # ten minutes. Ahead of `connected` and `ready`, whose remedies read
        # this state as a sidecar that is down or reconnecting.
        return CheckResult(
            name, FAIL,
            "another client is using this WhatsApp session: WhatsApp replaced "
            f"the connection {replaced} times, the sidecar has stopped "
            f"reconnecting and every send is refused; {counters}",
            remedy=(
                "Find and stop the other client, usually a copy of the "
                "session directory running on another host. The sidecar "
                "retries on its own after 15 minutes and then after an hour "
                "twice more, and the session comes back on the first retry "
                "that stays connected. Do not re-pair yet: the session is "
                "still valid."
            ),
            scope=DEPLOYMENT,
        )
    if status.get("session_down"):
        # Ahead of the `connected` and `ready` WARNs: only a FAIL reaches the
        # hourly sweep's alert (#1008).
        from .transport.whatsapp.baileys_runtime import SESSION_DOWN_REMEDY

        minutes = _as_count(status.get("session_down_seconds")) // 60
        return CheckResult(
            name, FAIL,
            f"the paired WhatsApp session has not been open for {minutes} "
            f"minutes, so no message is going in or out; {counters}",
            remedy=SESSION_DOWN_REMEDY,
            scope=DEPLOYMENT,
        )
    if not status.get("connected"):
        return CheckResult(
            name, WARN,
            f"no sidecar is connected to the bridge; {counters}",
            remedy=(
                "Check that the sidecar process is running — its own log is "
                "`sidecar.log` inside the session directory — and that "
                "[whatsapp.baileys] sidecar_command names it if this "
                "deployment does not run it as a unit of its own."
            ),
            scope=DEPLOYMENT,
        )
    if not status.get("ready"):
        # Connected but not paired, or mid-reconnect. Not a failure: an
        # unpaired deployment is the state every install starts in, and the
        # refusal at the send is what says so per message.
        #
        # **`session_unpaired` is what separates the two, and it is the whole
        # reason the field exists** (ISSUE-506). Both states reach this arm
        # and they want opposite remedies — one wants a pairing, the other
        # wants patience — and the send gate answers `REASON_SESSION_FATAL`
        # for the first, which reads identically to a logged-out session. So
        # the arm says which it is rather than offering both and letting the
        # operator guess; on a host nobody has paired this can stand for days.
        unpaired = bool(status.get("session_unpaired"))
        return CheckResult(
            name, WARN,
            (
                "the sidecar is connected and there is no paired WhatsApp "
                f"session, so every send is refused; {counters}"
                if unpaired else
                "the sidecar is connected and the WhatsApp session is not "
                f"open; {counters}"
            ),
            remedy=(
                "Pair from the admin Connections pane, or run `istota "
                "whatsapp pair --reset`. Sends are recorded as failed until a code "
                "is scanned; they are not queued."
                if unpaired else
                "The session is reconnecting; check `sidecar.log` in the "
                "session directory."
            ),
            scope=DEPLOYMENT,
        )

    refused = _as_count(status.get("rejected_connections"))
    if refused:
        # **Its own arm, because its remedy is not "read the log".** The
        # bridge accepts one sidecar at a time, so a refused connection means
        # a second one dialled -- two Baileys clients against one session
        # directory, the corruption `istota whatsapp pair` refuses a whole
        # running daemon to avoid. Nothing else in the deployment reports it
        # above a single log line.
        return CheckResult(
            name, WARN,
            f"a second WhatsApp sidecar has tried to connect; {counters}",
            remedy=(
                "Two sidecars against one session directory corrupt the "
                "paired credential. Check whether both [whatsapp.baileys] "
                "sidecar_command and a separate unit or compose service are "
                "running one, and leave exactly one."
            ),
            scope=DEPLOYMENT,
        )

    if replaced:
        return CheckResult(
            name, WARN,
            f"the WhatsApp session is open, and WhatsApp recently replaced "
            f"the connection ({replaced} times in the sidecar's current run); "
            f"{counters}",
            remedy=(
                "Another client is logging in with this session. Stop it: at "
                "five replacements in ten minutes the sidecar stops "
                "reconnecting and sends are refused. `sidecar.log` in the "
                "session directory records each close as status 440."
            ),
            scope=DEPLOYMENT,
        )

    lost = _as_count(status.get("dropped_events")) + _as_count(
        status.get("failed_events"),
    )
    if lost or _as_count(status.get("malformed_lines")):
        # A run of any of these is the spec's "trips a doctor warning", and
        # the three are reported together rather than separately because each
        # is a message that reached nobody and an operator's action is the
        # same: read the log.
        return CheckResult(
            name, WARN,
            f"the WhatsApp session is open, and messages have been lost; "
            f"{counters}",
            remedy=(
                "Search the daemon log for `whatsapp.baileys.` — a dropped "
                "event is a queue that filled, an unwritten one is a database "
                "that refused the write after every retry, and a malformed "
                "line is the two ends disagreeing about the protocol."
            ),
            scope=DEPLOYMENT,
        )
    return CheckResult(
        name, OK,
        f"the WhatsApp session is open; {counters}",
        scope=DEPLOYMENT,
    )


def _baileys_pairing_window(
    name: str, state: str, status: dict, counters: str,
) -> CheckResult:
    """What an open pairing window is, said on the arm an operator reads.

    **Every state here is a `WARN`, including the two that are going well**,
    and that is not noise-for-its-own-sake: `_send`'s pairing arm refuses every
    WhatsApp message definitely for the whole span, so a deployment with a
    window open is one whose WhatsApp surface is down — briefly, on purpose,
    and worth knowing about when a message did not arrive.

    `sidecar_absent` is the one the spec names, and it is the ISSUE-497
    residual reached from the other side: a failing `npm ci` in the update cron
    stops the unit and aborts before either restart arm, so the sidecar can be
    left down with the reason only in the update log. The remedy names both.

    The payload cannot reach here — `BridgeStatus` carries the window's state
    and deadline and no code, which `tests/test_whatsapp_pairing_relay.py`
    pins over the dataclass's field names — so nothing in this function has to
    be careful about that, and nothing later may make it have to be. `state`
    is rendered as it arrives rather than bounded, and that is safe for the
    same reason the fatal reason beside it is *not*: this one is one of
    `pairing_relay`'s own module constants, written by the bridge, where a
    fatal reason is a string the sidecar chose.
    """
    from .transport.whatsapp.pairing_relay import (
        STATE_AWAITING_SCAN, STATE_SIDECAR_ABSENT,
    )

    expires_at = status.get("pairing_expires_at")
    left = ""
    if isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool):
        left = f", {_duration(expires_at - time.time())} left"

    # **The one arm this shadows that has a remedy of its own.** A refused
    # connection means a second sidecar dialled, which is two Baileys clients
    # against one session directory — and mid-window is exactly when that
    # matters most, since the sequence renames the directory on the strength of
    # a drop it caused on the peer it adopted. Its own arm sits below this one
    # and is unreachable while a window is open, so the fact and its remedy
    # come along rather than being left to the counters.
    refused = _as_count(status.get("rejected_connections"))
    second = ""
    second_remedy = ""
    if refused:
        second = "; a second WhatsApp sidecar has tried to connect"
        second_remedy = (
            " Two sidecars against one session directory corrupt the paired "
            "credential: check whether both [whatsapp.baileys] "
            "sidecar_command and a separate unit or compose service are "
            "running one, and leave exactly one."
        )

    if state == STATE_SIDECAR_ABSENT:
        return CheckResult(
            name, WARN,
            f"a WhatsApp pairing window is open and no sidecar has connected "
            f"to receive it{left}{second}; {counters}",
            remedy=(
                "Check the sidecar's own unit or compose service — a failing "
                "`npm ci` in the update path stops it and records the reason "
                "only in the update log. A late sidecar still pairs while the "
                "window is open." + second_remedy
            ),
            scope=DEPLOYMENT,
        )
    if state == STATE_AWAITING_SCAN:
        return CheckResult(
            name, WARN,
            f"a WhatsApp pairing code is waiting to be scanned{left}{second}; "
            f"every send is refused until the window closes; {counters}",
            remedy=(
                "Scan it from WhatsApp's Linked Devices screen — the code is "
                "in Admin, Connections, or in the terminal that asked for it."
                + second_remedy
            ),
            scope=DEPLOYMENT,
        )
    # `awaiting_sidecar`, and anything a later state adds: the window is open,
    # no code has arrived, and the sidecar is on its way back from the frame
    # this sequence sent it.
    return CheckResult(
        name, WARN,
        f"a WhatsApp pairing window is open ({state}) and no code has arrived "
        f"yet{left}{second}; every send is refused until it closes; {counters}",
        remedy=(
            "Wait for the sidecar to restart and offer a code — Admin, "
            "Connections shows the window. Cancel it there if it was asked "
            "for by mistake." + second_remedy
        ),
        scope=DEPLOYMENT,
    )


def check_whatsapp_pairing_relay(config: "Config", probe: bool) -> CheckResult:
    """Whether the pairing relay file on disk is private, and whether it is
    still live.

    The relay is where a pairing code crosses from the process holding the
    bridge to the process serving `/admin`, and **a QR is a full-account
    WhatsApp credential** — whoever scans it becomes a linked device. It is
    written 0600 and unlinked when the window closes by any route, so on a
    healthy deployment this check usually reports that there is no file at all.

    Two things it answers, in the survey-not-repair posture
    `whatsapp.baileys_session` established: the file's mode and owner, and
    whether it has outlived the window it could belong to. The second needs no
    bridge, which is what makes it answerable from the web unit and from an
    operator's shell: a relay older than one window plus a margin cannot be
    serving a live window in any process, so it is residue — which
    `BaileysBridge.stop()` can leave behind when its cleanup task is cancelled
    mid-unlink, and which nothing sweeps until the next window closes.

    It **never reads the file**, only `lstat`s it. There is no arm here that
    needs the payload, and a diagnostic that opened it would be one rendering
    decision away from putting a credential in the boot log.

    Spawns nothing, so it is safe under `probe=False`, and it writes nothing.
    """
    name = "whatsapp.pairing_relay"
    skipped = _baileys_precondition(name, config)
    if skipped is not None:
        return skipped

    from .transport.whatsapp.baileys_bridge import (
        configured_pairing_window_seconds, default_pairing_relay_path,
    )
    from .transport.whatsapp.pairing_relay import RELAY_MODE

    try:
        path = default_pairing_relay_path(config)
    except (OSError, ValueError, RuntimeError) as exc:
        # `expanduser` answers `RuntimeError` for a `~unknownuser` value and a
        # null byte answers `ValueError`. Both come out of a config field.
        return CheckResult(
            name, WARN,
            f"[whatsapp.baileys] pairing_relay_path could not be resolved "
            f"({type(exc).__name__}), so the pairing relay was not examined",
            remedy=(
                "Correct [whatsapp.baileys] pairing_relay_path, or clear it to "
                "derive the file beside the framework database."
            ),
            scope=DEPLOYMENT,
        )
    remedy = (
        f"Remove {path}. It holds a pairing code, which is a full-account "
        "WhatsApp credential; the bridge rewrites it on the next window."
    )
    try:
        info = path.lstat()
    except FileNotFoundError:
        return CheckResult(
            name, OK,
            f"no WhatsApp pairing code is on disk ({path} does not exist)",
            scope=DEPLOYMENT,
        )
    except (OSError, ValueError) as exc:
        # `ValueError` because an embedded null byte in a configured
        # `pairing_relay_path` raises that rather than an `OSError`, and this
        # runs on the daemon's boot path.
        return CheckResult(
            name, WARN,
            f"{path} could not be read ({type(exc).__name__}), so the pairing "
            "relay's permissions were not established",
            remedy=remedy, scope=DEPLOYMENT,
        )

    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        # A symlink is the one that matters: the bridge publishes through
        # `os.replace`, which does not follow the final component, so a link
        # standing here is not what it writes to — it is something else
        # wearing the relay's name.
        return CheckResult(
            name, FAIL,
            f"{path} is not a regular file, so the WhatsApp pairing relay is "
            "not what this deployment writes",
            remedy=f"Remove {path}.", scope=DEPLOYMENT,
        )
    # Root is exempt for `whatsapp.baileys_session`'s reason: `sudo istota
    # doctor` is an ordinary invocation, and there `geteuid()` is 0 while the
    # file belongs to the daemon's account.
    if os.geteuid() != 0 and info.st_uid != os.geteuid():
        return CheckResult(
            name, FAIL,
            f"{path} is owned by uid {info.st_uid} and this process runs as "
            f"{os.geteuid()}; a WhatsApp pairing code belongs to another "
            "account",
            remedy=remedy, scope=DEPLOYMENT,
        )
    mode = stat.S_IMODE(info.st_mode)
    if mode != RELAY_MODE:
        return CheckResult(
            name, FAIL,
            f"{path} is {mode:04o}, not {RELAY_MODE:04o}; a WhatsApp pairing "
            "code is readable by another account",
            remedy=(
                f"Run `chmod {RELAY_MODE:04o} {path}`, or remove it — the "
                "bridge rewrites it on the next window."
            ),
            scope=DEPLOYMENT,
        )

    # **The bridge's own predicate, not `_setting_float`.** The two disagree on
    # values the loader permits, because that field is clamped at read rather
    # than validated at load: `pairing_window_seconds = 0` runs a 300s window
    # and would give a 120s staleness bound here, so every real pairing past
    # two minutes would be reported as a code nobody can scan — while
    # somebody is mid-scan. `.claude/rules/doctor.md`'s rule, which the
    # neighbouring arms already follow.
    window = configured_pairing_window_seconds(config)
    age = time.time() - info.st_mtime
    if age > max(window, 60.0) + 60.0:
        return CheckResult(
            name, WARN,
            f"{path} is {_duration(age)} old, longer than one pairing window, "
            "so it holds a code nothing can still scan",
            remedy=remedy, scope=DEPLOYMENT,
        )
    # **"owned by uid N" rather than "private to this account" under root**,
    # because that is the path where the ownership arm is skipped and a check
    # may not assert what it did not compare.
    owner = (
        "private to this account" if os.geteuid() != 0
        else f"owned by uid {info.st_uid}"
    )
    return CheckResult(
        name, OK,
        f"a WhatsApp pairing code is on disk at {path}, {RELAY_MODE:04o} and "
        f"{owner}, written {_duration(age)} ago",
        scope=DEPLOYMENT,
    )


#: Days a newer Baileys on the pinned line may be out before doctor warns.
#: Longer than Chrome's 7: releases are rarer and a bump wants a review, and
#: the urgent case, a protocol change that stops the session, is
#: `whatsapp.baileys_bridge`'s outage FAIL and alert (#1008) either way.
BAILEYS_TRAIL_WARN_DAYS = 14


def check_whatsapp_baileys_release(config: "Config", probe: bool) -> CheckResult:
    """Whether a newer Baileys than the sidecar's pin is out on npm (#1010).

    The pin moves only through `scripts/bump-baileys.sh`, a merge and
    `istota-stack update`, so nothing else says when that is due. Compares
    within the pinned line (`baileys_release.newer_on_line`). The registry
    unreachable is OK with the pin named, since that is no fault of the install.
    """
    name = "whatsapp.baileys_release"
    skipped = _baileys_precondition(name, config)
    if skipped is not None:
        return skipped
    if not probe:
        return CheckResult(name, SKIP, "the npm registry was not probed", scope=DEPLOYMENT)

    from .transport.whatsapp import baileys_release
    from .transport.whatsapp.baileys_bridge import shipped_library_version

    pinned = shipped_library_version()
    if not pinned:
        return CheckResult(
            name, SKIP, "this install has no sidecar package.json to read the pin from",
            scope=DEPLOYMENT,
        )
    if baileys_release.version_key(pinned) is None:
        return CheckResult(
            name, WARN, f"the sidecar pins Baileys as {pinned!r}, which is not an exact version",
            remedy="Pin an exact version with `scripts/bump-baileys.sh <version>`.",
            scope=DEPLOYMENT,
        )
    try:
        releases = baileys_release.fetch_releases()
    except baileys_release.RegistryUnavailable as exc:
        return CheckResult(
            name, OK, f"Baileys {pinned}; the npm registry could not be read ({exc})",
            scope=DEPLOYMENT,
        )
    newest, since = baileys_release.newer_on_line(pinned, releases)
    if newest is None or since is None:
        return CheckResult(
            name, OK, f"Baileys {pinned} is the newest release on its line", scope=DEPLOYMENT,
        )
    days = int((_utcnow() - since).total_seconds() // 86400)
    detail = (f"Baileys {pinned} is behind {newest.text}; "
              f"a newer release has been out for {days} days")
    if days > BAILEYS_TRAIL_WARN_DAYS:
        return CheckResult(
            name, WARN, detail,
            remedy=(f"In a checkout, run `scripts/bump-baileys.sh {newest.text}`, review "
                    "and merge the change, then run `istota-stack update`."),
            scope=DEPLOYMENT,
        )
    return CheckResult(name, OK, detail, scope=DEPLOYMENT)


def check_whatsapp_baileys_session(config: "Config", probe: bool) -> CheckResult:
    """Whether every paired-session credential on this host is private.

    **Every one**, not only the live directory, and that plural is the pairing
    flow's own doing. A re-pair moves the old session to a timestamped sibling
    rather than deleting it, and nothing sweeps those — so where there used to
    be exactly one full-account credential on disk, which this check covered,
    there can now be N, and covering the live one alone would be a silent drop
    in coverage that reads as coverage. The archive pass is what closes it.

    Two passes, and the second changes nothing at all:

    - The **live** directory, `_baileys_live_session` below: owned by this
      account, 0700, nothing inside it wider than 0600.
    - The **archives**, surveyed and never touched. `session_archives` finds
      them by the writer's own naming rule and `survey_session_files` asks each
      one the same question the live pass asks. Never `harden_session_files`:
      the reason the live pass stopped repairing applies with more force to a
      directory nothing is writing, since there is no start path here that
      would narrow it again and a self-clearing report is one the hourly
      sweep's transition alerting sees exactly once.

    The archive pass runs even where the live directory is **absent**, which is
    the case worth being deliberate about: a host that re-paired and then had
    its session removed holds its only WhatsApp credential in an archive, and
    returning early on the unpaired arm would report that host as merely
    unpaired.

    **Precedence is live-first, and an archive finding is never dropped.** A
    live failure is the credential in use, so it is what the status reports;
    the archive count and any exposure in it are appended to the detail either
    way, and the remedy names both. The count is also the point: nothing
    sweeps an archive, so a diagnostic saying how many there are is the other
    half of the decision not to.

    Spawns nothing, so it is safe under `probe=False`. It **reads** the
    filesystem and never writes: `ensure_session_dir` creates and tightens and
    is deliberately not called from a diagnostic, which must not make the thing
    it is reporting on.
    """
    name = "whatsapp.baileys_session"
    skipped = _baileys_precondition(name, config)
    if skipped is not None:
        return skipped

    from .transport.whatsapp.baileys_bridge import (
        default_session_dir, session_archives,
    )
    from .transport.whatsapp import state_move
    from .transport.whatsapp.state_dir import state_dir

    # Ahead of the live pass, whose answer for the empty new path is "pair the
    # number": with the move pending that remedy would pair over the session
    # still sitting beside the database (ISSUE-1216).
    unmoved = state_move.unmoved_old_layout(config)
    if unmoved:
        return CheckResult(
            name, FAIL,
            f"the WhatsApp session and media are still beside the database "
            f"({', '.join(str(p) for p in unmoved)}), not in "
            f"{state_dir(config)}; the Baileys bridge and the sidecar do not "
            "start until they are moved",
            remedy=(
                "Read the daemon's `whatsapp.state_move_failed` log line for "
                "the reason, fix it, and restart the daemon: the move runs when "
                "the bridge starts. Do not pair again; the old files are kept "
                "until the move is verified."
            ),
            scope=DEPLOYMENT,
        )

    try:
        path = default_session_dir(config)
    except (OSError, ValueError, RuntimeError) as exc:
        # `expanduser` answers `RuntimeError` for a `~unknownuser` value and a
        # null byte answers `ValueError`, neither of which is an `OSError`.
        # Both come out of a config field, so this is an operator's typo and
        # not a fault of the deployment's session.
        return CheckResult(
            name, WARN,
            f"[whatsapp.baileys] session_dir could not be resolved "
            f"({type(exc).__name__}), so the paired session was not examined",
            remedy=(
                "Correct [whatsapp.baileys] session_dir, or clear it to derive "
                "the directory beside the framework database."
            ),
            scope=DEPLOYMENT,
        )
    live = _baileys_live_session(name, path)

    archives = session_archives(path)
    if not archives:
        return live
    return _baileys_archive_survey(name, path, archives, live)


def _baileys_archive_survey(
    name: str, path: Path, archives: list[Path], live: CheckResult,
) -> CheckResult:
    """The read-only second pass over the sessions a re-pair moved aside.

    Three questions per archive, which is the same three the live pass asks —
    its own mode, its owner, and whether anything inside it is wider than
    0600. Asking only the third would leave the remedy claiming more than the
    check verified, which is the gap that made this pass necessary one level
    up: `rename(2)` preserves a directory's mode, so a wide archive directory
    means somebody has since changed it, and an archive is no less a
    full-account credential for being the previous one.
    """
    from .transport.whatsapp.baileys_bridge import (
        session_archive_stamp, survey_session_files,
    )

    wide = sum(survey_session_files(archive) for archive in archives)
    loose = 0
    for archive in archives:
        try:
            info = archive.lstat()
        except (OSError, ValueError):
            continue
        if stat.S_IMODE(info.st_mode) != 0o700:
            loose += 1
        elif os.geteuid() != 0 and info.st_uid != os.geteuid():
            # Root is exempt for `_baileys_live_session`'s reason: `sudo istota
            # doctor` is an ordinary invocation, and there the archive belongs
            # to the daemon's account while `geteuid()` is 0.
            loose += 1

    # The oldest *parseable* stamp rather than `archives[0]`'s. The name filter
    # accepts any `\d{8}T\d{6}Z`, which includes an impossible date and a
    # non-ASCII digit run, and such a name sorts ahead of every real one — so
    # reading the first entry's stamp would drop the age clause while still
    # counting the archive.
    stamps = [
        stamp for stamp in (session_archive_stamp(a) for a in archives)
        if stamp is not None
    ]
    age = ""
    if stamps:
        # Through `_duration`, which clamps a negative to zero: the stamp is a
        # wall-clock reading from whichever host wrote it, so a clock that
        # moved would otherwise render a negative age into the boot log.
        seconds = (datetime.now(timezone.utc) - min(stamps)).total_seconds()
        age = f", the oldest {_duration(seconds)} old"
    note = (
        f"{len(archives)} archived session(s) sit beside it, holding "
        f"{wide} file(s) wider than 0600 in {loose} directory/ies that are "
        f"not 0700 or not this account's{age}"
    )
    archive_remedy = (
        "Each archive is a full-account WhatsApp credential a re-pair moved "
        f"aside, and nothing deletes one. Once the live session works, remove "
        f"them or narrow them: `chmod 0700 {path}.*` and `chmod 0600 "
        f"{path}.*/*`."
    )
    if live.status == FAIL:
        # The live credential is the one in use, so it keeps the status and the
        # remedy it earned — but the archive finding rides along rather than
        # being lost behind it.
        return replace(
            live,
            detail=f"{live.detail}; {note}",
            remedy=f"{live.remedy} {archive_remedy}",
        )
    if wide or loose:
        return CheckResult(
            name, FAIL,
            # **The live detail is carried even here**, because live is `WARN`
            # on this branch rather than clean: an unpaired host, or one whose
            # session directory could not be read. Reporting the archive alone
            # would tell an operator holding an exposed archive *and* no live
            # session only about the first of the two.
            f"{live.detail}; {wide} file(s) and {loose} directory/ies in "
            f"{len(archives)} archived WhatsApp session(s) beside {path} are "
            f"not private to this account; an archive is a full-account "
            f"credential too{age}",
            remedy=f"{archive_remedy} {live.remedy}".strip(),
            scope=DEPLOYMENT,
        )
    return replace(live, detail=f"{live.detail}; {note}")


def _baileys_live_session(name: str, path: Path) -> CheckResult:
    """Whether the live session directory is private to this account.

    It holds a **full-account credential**: anything that can read it can send
    and read as the paired WhatsApp number, with no second factor and nothing
    the account holder would see. It is bound into no sandbox at any path, so
    what is left to check is the filesystem — that it is a directory this
    account owns, that its mode is 0700, and that nothing inside it is wider
    than 0600.

    The predicates are `baileys_bridge`'s own rather than a second copy, on
    the precedent `.claude/rules/doctor.md` records for
    `executor.mask_shadowed_by`: `default_session_dir` resolves the same path
    the bridge uses, and the counters come from `harden_session_files`, which
    is the function that does the narrowing. A copy here would let this pass
    while the bridge disagreed.

    Spawns nothing, so it is safe under `probe=False`. It **reads** the
    filesystem and never writes: `ensure_session_dir` creates and tightens and
    is deliberately not called from a diagnostic, which must not make the
    thing it is reporting on.
    """
    remedy = (
        f"Run `chmod 0700 {path}` and `chmod 0600 {path}/*`. To re-pair "
        "instead, use Admin, Connections, or run `istota whatsapp pair "
        "--reset`, which moves the old session aside rather than deleting it."
    )
    try:
        info = path.lstat()
    except FileNotFoundError:
        # Not a failure. It is the state of every deployment that has not
        # paired yet, and pairing is what creates it.
        return CheckResult(
            name, WARN,
            f"{path} does not exist, so this deployment has no paired "
            "WhatsApp session",
            remedy=(
                "Pair the number from Admin, Connections, or with `istota "
                "whatsapp pair --reset`."
            ),
            scope=DEPLOYMENT,
        )
    except (OSError, ValueError) as exc:
        # `ValueError` because an embedded null byte in a configured
        # `session_dir` raises that rather than an `OSError` — measured, and
        # it escaped to `run_checks`' catch-all, which reported the exception
        # text as a `FAIL` about a deployment whose session was fine.
        return CheckResult(
            name, WARN,
            f"{path} could not be read ({type(exc).__name__}), so the paired "
            "session's permissions were not established",
            remedy=remedy, scope=DEPLOYMENT,
        )

    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        # A symlink is the one that matters: it points the credential
        # somewhere this check never looked, and `lstat` is what sees it.
        return CheckResult(
            name, FAIL,
            f"{path} is not a directory, so the paired WhatsApp session is "
            "somewhere this deployment did not put it",
            remedy=(
                f"Remove {path} and pair the number again."
            ),
            scope=DEPLOYMENT,
        )
    # **Skipped under root, and the remedy never names this process's uid.**
    # `sudo istota doctor` is an ordinary invocation, and there `geteuid()` is
    # 0 while the directory belongs to the daemon's account -- so the arm
    # FAILed a correctly-installed deployment, and the remedy it printed
    # (`chown -R 0 ...`) makes the credential unreadable by the daemon and
    # `ensure_session_dir` refuse it on the next start. Root can read the
    # directory whatever its owner, so there is nothing this arm can tell an
    # operator from there that is both true and useful.
    if os.geteuid() != 0 and info.st_uid != os.geteuid():
        return CheckResult(
            name, FAIL,
            f"{path} is owned by uid {info.st_uid} and this process runs as "
            f"{os.geteuid()}; a full-account WhatsApp credential belongs to "
            "another account",
            remedy=(
                f"Give {path} back to the account the istota daemon runs as, "
                "or remove it and pair the number again."
            ),
            scope=DEPLOYMENT,
        )
    mode = stat.S_IMODE(info.st_mode)
    if mode != 0o700:
        return CheckResult(
            name, FAIL,
            f"{path} is {mode:04o}, not 0700; a full-account WhatsApp "
            "credential is reachable by another account",
            remedy=remedy, scope=DEPLOYMENT,
        )

    from .transport.whatsapp.baileys_bridge import survey_session_files

    # **The survey, never `harden_session_files`.** This ran the narrowing
    # pass, which made a diagnostic the second writer of a full-account
    # credential's permissions -- from whichever of four processes happened to
    # run first -- and then self-cleared: the second run reported `OK`, so the
    # hourly sweep's transition alerting could see the exposure once and an
    # operator rerunning the command to confirm saw a clean tree. The bridge
    # still narrows on its own start path, which is where a repair belongs.
    wide = survey_session_files(path)
    if wide:
        return CheckResult(
            name, FAIL,
            f"{wide} file(s) under {path} are wider than 0600; a "
            "full-account WhatsApp credential is readable by another account",
            remedy=remedy, scope=DEPLOYMENT,
        )
    return CheckResult(
        name, OK,
        f"the paired WhatsApp session at {path} is 0700 and private",
        scope=DEPLOYMENT,
    )


#: How many duplicated addresses `users.email_address_uniqueness` names before
#: it summarises the rest as a count, so the detail stays one readable line.
_DUPLICATE_ADDRESSES_SHOWN = 10


def check_email_confirmation_answers(config: "Config", probe: bool) -> CheckResult:
    """Whether a user whose alerts reach only email can answer a held task.

    The email gate's request goes by the ``alert`` route, and an answer by mail
    is accepted only with ``[email] authserv_id`` set (ISSUE-649). A user whose
    alerts resolve to email alone, on a deployment without it, is asked a
    question they can answer only from a surface the request does not reach,
    and the held mail is cancelled at ``confirmation_timeout_minutes``. A count
    rather than user ids, since the detail reaches the boot log and the admin
    Health pane. Reads config only; spawns nothing.
    """
    from istota.notifications.delivery import resolve_destinations
    from istota.transport.email.answers import email_answers_available

    name = "email.confirmation_answers"
    if not config.email.enabled:
        return CheckResult(name, SKIP, "email is disabled", scope=DEPLOYMENT)
    if email_answers_available(config):
        return CheckResult(
            name, OK, "held tasks can be answered by email (authserv_id is set)",
            scope=DEPLOYMENT,
        )
    email_only = 0
    for user_id in config.users:
        try:
            dests = resolve_destinations(config, user_id, "alert")
        except Exception:  # noqa: BLE001 - a check never raises
            continue
        # ntfy carries no answer either, so email plus ntfy counts too.
        surfaces = {d.surface for d in dests}
        if "email" in surfaces and surfaces <= {"email", "ntfy"}:
            email_only += 1
    if not email_only:
        return CheckResult(
            name, OK,
            "no user's alerts reach only email; answers by email are off "
            "(authserv_id is not set)",
            scope=DEPLOYMENT,
        )
    return CheckResult(
        name, WARN,
        f"{email_only} user(s) receive confirmation requests only by email "
        "(or email and ntfy) and cannot answer them there, because "
        "email.authserv_id is not set",
        remedy=(
            "Set `[email] authserv_id` to your mail server's authserv-id so an "
            "authenticated answer by email is accepted, or route those users' "
            "alerts to a surface they can answer from as well (web or Talk)."
        ),
        scope=DEPLOYMENT,
    )


def check_email_sender_flags(config: "Config", probe: bool) -> CheckResult:
    """Whether a sender flag can be earned on this deployment.

    A flag takes a strict DMARC pass under `authserv_id`, so with none set no
    flag is recorded and no sender is ever held. That matters to a user whose
    `trusted_email_senders` holds a pattern, whose mail otherwise runs unheld.
    A count rather than user ids or addresses, since the detail reaches the boot
    log and the admin Health pane. Reads config only.
    """
    from istota.config import is_trust_pattern
    from istota.transport.email.answers import email_answers_available

    name = "email.sender_flags"
    if not config.email.enabled or config.scheduler.email_sender_flag_hold_threshold <= 0:
        return CheckResult(
            name, OK, "sender flags are inactive (email or holding is off)",
            scope=DEPLOYMENT,
        )
    if email_answers_available(config):
        return CheckResult(
            name, OK,
            "sender flags are earned on the mail server's DMARC verdict "
            "(authserv_id is set)",
            scope=DEPLOYMENT,
        )
    pattern_users = 0
    for user in config.users.values():
        if any(is_trust_pattern(entry) for entry in user.trusted_email_senders):
            pattern_users += 1
    if not pattern_users:
        return CheckResult(
            name, OK,
            "sender flags are ignored without email.authserv_id, and no user's "
            "trusted senders hold a pattern, so such mail is already gated",
            scope=DEPLOYMENT,
        )
    return CheckResult(
        name, WARN,
        "sender flags are ignored because email.authserv_id is not set, and "
        f"{pattern_users} user(s) trust senders by pattern, so mail from a repeat "
        "offender still runs unheld for them",
        remedy=(
            "Set `[email] authserv_id` to your mail server's authserv-id, the name "
            "before the first semicolon of the topmost Authentication-Results header "
            "in the raw source of a message this mailbox received."
        ),
        scope=DEPLOYMENT,
    )


def check_email_catch_all_trust(config: "Config", probe: bool) -> CheckResult:
    """Whether any user trusts every address, and so skips both mail gates.

    A count rather than user ids or patterns, since the detail reaches the boot
    log and the admin Health pane. Reads config only.
    """
    from istota.mail.outbound_policy import matches_every_address

    name = "email.catch_all_trust"
    catch_all_users = 0
    for user in config.users.values():
        if any(matches_every_address(entry) for entry in user.trusted_email_senders):
            catch_all_users += 1
    if not catch_all_users:
        return CheckResult(
            name, OK, "no user's trusted senders match every address",
            scope=DEPLOYMENT,
        )
    floor = config.email.outbound_approval_floor
    if floor == "off":
        unheld = (
            "A user who wants mail to go out without approval can choose that in "
            "Settings, Email, Sending mail."
        )
    else:
        # Settings offers only levels at or above the floor, so unheld mail is
        # not on the list until the operator lowers it.
        unheld = (
            f"The outbound approval floor is `{floor}`, so no user can choose "
            "unheld mail in Settings. To allow it, set `[email] "
            'outbound_approval_floor = "off"` (and `outbound_approval_default` '
            "to keep everyone else held), then the user can choose it in "
            "Settings, Email, Sending mail."
        )
    return CheckResult(
        name, WARN,
        f"{catch_all_users} user(s) have a trusted sender pattern that matches "
        "every address",
        remedy=(
            "A catch-all trusted sender skips the inbound gate and the outbound "
            f"approval for every address. {unheld} A user who wants unknown "
            "senders answered can choose that in Settings, Email, instead "
            "of a catch-all trusted sender. Narrow the pattern otherwise."
        ),
        scope=DEPLOYMENT,
    )


def check_email_answer_unknown_senders_auth(config: "Config", probe: bool) -> CheckResult:
    """Whether users who answer unknown senders have the sender checks behind them.

    A stranger is answered only when the mail server proves the address, which is
    read under `authserv_id`, so without one every such mail is passed on. A count rather than user ids,
    since the detail reaches the boot log and the admin Health pane. Reads config only.
    """
    from istota.mail.correspondence import answers_unknown_senders
    from istota.transport.email.answers import email_answers_available

    name = "email.answer_unknown_senders_auth"
    if not config.email.enabled:
        return CheckResult(name, SKIP, "email is disabled", scope=DEPLOYMENT)
    if email_answers_available(config):
        return CheckResult(
            name, OK,
            "unknown senders are answered only behind the mail server's DMARC "
            "verdict (authserv_id is set)",
            scope=DEPLOYMENT,
        )
    answering = sum(
        1 for user_id in config.users if answers_unknown_senders(config, user_id)
    )
    if not answering:
        return CheckResult(
            name, OK,
            "authserv_id is not set, and no user answers unknown senders",
            scope=DEPLOYMENT,
        )
    return CheckResult(
        name, WARN,
        f"{answering} user(s) answer unknown senders and email.authserv_id is "
        "not set",
        remedy=(
            "Set `[email] authserv_id` to your mail server's authserv-id, the name "
            "before the first semicolon of the topmost Authentication-Results header "
            "in the raw source of a message this mailbox received, so a sender "
            "claiming a user's own address is checked. Without it, sender flags "
            "never count, and mail from unknown senders is passed on to a person "
            "instead of answered."
        ),
        scope=DEPLOYMENT,
    )


def check_email_sender_match(config: "Config", probe: bool) -> CheckResult:
    """Whether mail from a user's own address is trusted on its `From:` alone.

    `confirm_sender_match = "off"` treats a `From:` naming one of the user's own
    addresses as proof the user sent it, which holds only where the receiving
    MTA enforces DMARC (ISSUE-746). It is what a config without the key runs;
    a new install gets `gate` or `verify` written (#1412), and an older one is
    not changed by an update, so this tells its operator. Reads config only.
    """
    name = "email.sender_match"
    if not config.email.enabled:
        return CheckResult(name, SKIP, "email is disabled", scope=DEPLOYMENT)
    policy = config.email.confirm_sender_match
    if policy == "verify":
        return CheckResult(
            name, OK,
            "mail from a user's own address is checked against "
            f"{config.email.authserv_id}'s DMARC verdict",
            scope=DEPLOYMENT,
        )
    if policy == "gate":
        return CheckResult(
            name, OK, "every mail from a user's own address is held for confirmation",
            scope=DEPLOYMENT,
        )
    return CheckResult(
        name, WARN,
        'email.confirm_sender_match is "off": a From: line naming a user\'s own '
        "address is taken as proof that user sent the mail, which holds only if "
        "your mail server rejects forged mail (DMARC enforcement)",
        remedy=(
            'Set `[email] confirm_sender_match = "gate"` to have every such mail wait '
            "for that user's yes, as a new install does. To run what passes the "
            "check without asking, set `[email] authserv_id` to your mail server's "
            "authserv-id and "
            '`confirm_sender_match = "verify"`. The authserv-id is the name before '
            "the first semicolon of the topmost Authentication-Results header in the "
            "raw source of a message this mailbox received, such as `mx.google.com` "
            "for Gmail. While it is blank, the daemon log names the value it saw on "
            "the first message that passed."
        ),
        scope=DEPLOYMENT,
    )


#: How many recent mails `email.alias_recipient_header` goes by, so that a server
#: changed today is judged on today's mail before long.
_ALIAS_RECENT_MAILS = 50
#: Discarded mails in a day past which `email.alias_volume` warns.
_ALIAS_FLOOD_PER_DAY = 1000
_ALIAS_DB_REMEDY = "Check `runtime.framework_db`, which reports on the database itself."


def _catchall_gate(name: str, config: "Config") -> CheckResult | None:
    if not config.email.enabled:
        return CheckResult(name, SKIP, "email is disabled", scope=DEPLOYMENT)
    if not config.email.catchall_domain:
        return CheckResult(name, SKIP, "catch-all mode is off", scope=DEPLOYMENT)
    return None


def _catchall_settings_read_as_off(config: "Config") -> list[str]:
    """What the config file asks for and the loader did not take. It corrects
    both keys towards less, and only the file still says what was meant."""
    table = _config_document(config).get("email")
    table = table if isinstance(table, dict) else {}
    found = []
    if table.get("catchall_domain") is True and not config.email.catchall_domain:
        found.append("[email] catchall_domain is read as false, because bot_email has no domain")
    if table.get("send_as", "off") != "off" and config.email.send_as == "off":
        found.append(
            "[email] send_as is read as off, because "
            + ("its value is not known" if config.email.catchall_domain else "it needs catchall_domain")
            + ", so all mail leaves from bot_email"
        )
    return found


def _alias_mx_finding(config: "Config", probe: bool) -> tuple[str, str]:
    """What DNS says about the bot's domain, as ``(note, problem)`` with one empty."""
    from istota.mail.domain_dns import check_address_domain
    from istota.mail.providers import get_provider

    domain = config.email.bot_domain
    if not probe:
        return f"the MX of {domain} was not looked up", ""
    found = check_address_domain(config.email.bot_email, config.email.provider)
    hosts = ", ".join(found["mx"][:3])
    provider = get_provider(config.email.provider)
    chosen = provider.name if provider is not None else ""
    return {
        "ok": (f"the MX of {domain} is {chosen}'s ({hosts})", ""),
        "mx": (f"the MX of {domain} is {hosts}", ""),
        "elsewhere": ("", f"the MX of {domain} is {hosts}, which is not {chosen}'s, the provider in "
                          "[email] provider"),
        "none": ("", f"{domain} has no MX record"),
        "cname": ("", f"{domain} is a CNAME, beside which DNS allows no MX record"),
        "no_mail": ("", f"the MX of {domain} says that it takes no mail"),
        "failed": (f"the MX of {domain} could not be looked up", ""),
    }.get(found["state"], (f"{domain} is not a public name, so its MX was not looked up", ""))


def check_email_alias_config(config: "Config", probe: bool) -> CheckResult:
    """Whether what catch-all mode needs around it is in place.

    It cannot see that the server delivers every address, or that nobody else
    has mail at the domain: the first shows in the two checks below and in
    `istota email probe`, the second is the operator's promise. User ids are
    named because the operator has to know which; an alias never is.
    """
    from contextlib import closing

    from istota.mail import ownership

    name = "email.alias_config"
    email = config.email
    if not email.enabled:
        return CheckResult(name, SKIP, "email is disabled", scope=DEPLOYMENT)
    problems = _catchall_settings_read_as_off(config)
    remedies = ["Correct the [email] settings on Admin > Configuration."] if problems else []
    if not email.catchall_domain:
        if not problems:
            return _catchall_gate(name, config)
        return CheckResult(name, WARN, "; ".join(problems), remedy=remedies[0], scope=DEPLOYMENT)

    note, wrong_mx = _alias_mx_finding(config, probe)
    if wrong_mx:
        problems.append(wrong_mx)
        remedies.append(
            f"Point the MX of {email.bot_domain} at the server that has the bot's mailbox, or "
            "correct [email] provider."
        )

    refused = ownership.taken_user_ids_warning(email, config.users)
    if refused:
        problems.append(refused)
    no_address = sorted(
        user_id for user_id in config.users
        if not ownership.has_bare_address(config, user_id)
        and not ownership.user_id_refusal(email, user_id)
    )
    if no_address:
        problems.append(
            f"user ID(s) {', '.join(map(repr, no_address))} cannot be the part of an address before "
            "the @ here, so such a user keeps the plus address"
        )
    if refused or no_address:
        remedies.append("A plus address works as before. For the short form, give the user another ID.")

    own_domain = sorted(
        user_id for user_id, user in config.users.items()
        if any(ownership.sent_from_own_domain(config, address) for address in user.email_addresses)
    )
    if own_domain:
        problems.append(
            f"user(s) {', '.join(map(repr, own_domain))} have an address at {email.bot_domain} among "
            "their own, and mail from that domain is dropped"
        )
        remedies.append(
            f"Nobody has a mailbox at {email.bot_domain} in catch-all mode: take the address out of "
            "Settings > Account and use another."
        )

    if Path(config.db_path).exists():
        try:
            with closing(sqlite_util.connect_read_only(config.db_path)) as conn:
                aliases = {row[0] for row in conn.execute("SELECT alias FROM email_aliases")}
                reserved = conn.execute(
                    "SELECT COUNT(*) FROM processed_emails WHERE routing_method = 'reserved' "
                    "AND processed_at > datetime('now', '-1 day')"
                ).fetchone()[0]
        except Exception as exc:  # noqa: BLE001 - a check never raises
            problems.append(f"the aliases could not be read: {type(exc).__name__}")
            remedies.append(_ALIAS_DB_REMEDY)
        else:
            shadowed = sorted(
                user_id for user_id in config.users
                if f"{user_id.lower()}@{email.bot_domain}" in aliases
            )
            if shadowed:
                problems.append(
                    f"the address of user(s) {', '.join(map(repr, shadowed))} is an alias as well, and "
                    "mail to it goes to the alias"
                )
                remedies.append(
                    "An alias keeps its address after it is turned off, so give the user another ID. "
                    "Their plus address works."
                )
            if reserved:
                problems.append(
                    f"{reserved} mail(s) in the last day were to an address in [email.alias] "
                    "reserved_local_parts, and Istota discarded them"
                )
                remedies.append(
                    "Have the mail server answer those addresses itself, such as postmaster@ and "
                    "abuse@, and not deliver them to the bot's mailbox."
                )

    if problems:
        return CheckResult(
            name, WARN, "; ".join([*problems, *([note] if note else [])]),
            remedy=" ".join(remedies), scope=DEPLOYMENT,
        )
    return CheckResult(name, OK, f"catch-all mode is on for {email.bot_domain}; {note}", scope=DEPLOYMENT)


def _reads_newsletters(sources) -> bool:
    """Whether a briefing or block with these sources has an email one."""
    return any(isinstance(source, dict) and source.get("kind") == "email" for source in sources)


def check_email_shared_address(config: "Config", probe: bool) -> CheckResult:
    """Whether what reads mail for everybody has an address to read.

    A shared block or a group briefing with an email source finds nothing
    without one, and a block goes on showing what it made last, so neither
    says so itself.
    """
    import json
    from contextlib import closing

    from istota.mail.ownership import shared_mail_address

    name = "email.shared_address"
    if not config.email.enabled:
        return CheckResult(name, SKIP, "email is disabled", scope=DEPLOYMENT)
    address = shared_mail_address(config.email)
    if address is not None:
        return CheckResult(name, OK, f"every user can read mail to {address}", scope=DEPLOYMENT)

    problems = []
    table = _config_document(config).get("email")
    written = table.get("shared_address") if isinstance(table, dict) else None
    if written:
        problems.append(f"[email] shared_address = {written!r} cannot be used, so there is no shared address")
    readers = [
        f"shared block {block.name!r}" for block in config.briefings.shared_blocks
        if block.enabled and _reads_newsletters(block.sources)
    ]
    try:
        if Path(config.db_path).is_file():
            from istota.briefings.group_store import definition_sources

            with closing(sqlite_util.connect_read_only(config.db_path)) as conn:
                rows = conn.execute(
                    "SELECT d.name, d.group_id, d.generation_mode, d.generation_json "
                    "FROM group_briefing_configs d JOIN groups g ON g.group_id = d.group_id "
                    "WHERE d.enabled = 1 AND d.deleted_at IS NULL AND d.admin_hold_at IS NULL "
                    "AND g.archived_at IS NULL ORDER BY d.group_id, d.name"
                ).fetchall()
            readers += [
                f"briefing {row[0]!r} of group {row[1]!r}" for row in rows
                if _reads_newsletters(definition_sources(
                    {"generation_mode": row[2], "generation": json.loads(row[3])},
                ))
            ]
    except Exception as exc:  # noqa: BLE001 - a check never raises
        problems.append(f"the group briefings could not be read: {type(exc).__name__}")
    if readers:
        problems.append(
            f"{', '.join(readers)} read(s) mail to the shared address, and there is none, so no "
            "newsletter reaches them"
        )
    if not problems:
        return CheckResult(name, OK, "there is no shared address, and nothing needs one", scope=DEPLOYMENT)
    return CheckResult(
        name, WARN, "; ".join(problems),
        remedy="Set [email] shared_address on Admin > Configuration to a name that is not a user's ID, "
               "an alias or the bot's own, and subscribe to the newsletters with that address.",
        scope=DEPLOYMENT,
    )


def check_email_alias_recipient_header(config: "Config", probe: bool) -> CheckResult:
    """Which header the mail server names an alias in, going by the mail that came.

    A mail Bcc'd to an alias has it in no other place, so a server that names it
    in none of `[email.alias] recipient_headers` leaves such a mail unmatched.
    Header names and counts only, never an address.
    """
    from contextlib import closing

    from istota.mail.ownership import TO_CC

    name = "email.alias_recipient_header"
    gate = _catchall_gate(name, config)
    if gate is not None:
        return gate
    try:
        with closing(sqlite_util.connect_read_only(config.db_path)) as conn:
            rows = conn.execute(
                "SELECT recipient_source, COUNT(*) FROM (SELECT recipient_source FROM processed_emails "
                "WHERE routing_method IN ('alias', 'alias_unknown', 'alias_revoked', 'alias_orphaned', "
                "'alias_throttled') AND recipient_source IS NOT NULL "
                "AND processed_at > datetime('now', '-30 days') "
                "ORDER BY id DESC LIMIT ?) GROUP BY recipient_source ORDER BY COUNT(*) DESC, recipient_source",
                (_ALIAS_RECENT_MAILS,),
            ).fetchall()
    except Exception as exc:  # noqa: BLE001 - a check never raises
        return CheckResult(
            name, WARN, f"the mail ledger could not be read: {type(exc).__name__}",
            remedy=_ALIAS_DB_REMEDY, scope=DEPLOYMENT,
        )
    if not rows:
        return CheckResult(
            name, SKIP, "no mail to an alias came in the last 30 days; `istota email probe` tests the "
            "mail server", scope=DEPLOYMENT,
        )
    counts = dict(rows)
    fallback = counts.pop(TO_CC, 0)
    if counts:
        named = ", ".join(f"{header} ({count})" for header, count in counts.items())
        also = f"; {fallback} named it only in To or Cc" if fallback else ""
        return CheckResult(
            name, OK, f"the mail server names an alias in {named} on recent mail{also}", scope=DEPLOYMENT,
        )
    return CheckResult(
        name, WARN,
        f"the last {fallback} mail(s) to an alias named it only in To or Cc, and in no header listed in "
        "[email.alias] recipient_headers, so a mail Bcc'd to an alias would not be matched to it",
        remedy=(
            "Run `istota email probe`. It says which header the mail server writes the address into, to "
            "add to [email.alias] recipient_headers, or that it writes none."
        ),
        scope=DEPLOYMENT,
    )


def check_email_alias_volume(config: "Config", probe: bool) -> CheckResult:
    """How much mail catch-all mode took in over the last day, and what became of it.

    Mail to addresses nobody has waits in the same queue as everybody's, so a
    flood shows here before it is noticed as slow mail. Counts only. An unknown
    address can also be a signup's that is not given out yet.
    """
    from contextlib import closing

    name = "email.alias_volume"
    gate = _catchall_gate(name, config)
    if gate is not None:
        return gate
    try:
        with closing(sqlite_util.connect_read_only(config.db_path)) as conn:
            counts = dict(conn.execute(
                "SELECT routing_method, COUNT(*) FROM processed_emails "
                "WHERE processed_at > datetime('now', '-1 day') GROUP BY routing_method"
            ).fetchall())
    except Exception as exc:  # noqa: BLE001 - a check never raises
        return CheckResult(
            name, WARN, f"the mail ledger could not be read: {type(exc).__name__}",
            remedy=_ALIAS_DB_REMEDY, scope=DEPLOYMENT,
        )
    taken, unknown, throttled = (
        counts.get(route, 0) for route in ("alias", "alias_unknown", "alias_throttled"))
    ended = counts.get("alias_revoked", 0) + counts.get("alias_orphaned", 0)
    detail = (
        f"in the last day: {taken} mail(s) to aliases in use, {ended} to aliases turned off, "
        f"{unknown} to addresses nobody has, {throttled} over an alias's hourly limit"
    )
    if not (taken or ended or unknown or throttled):
        return CheckResult(
            name, OK, detail + ". If an alias should have had mail, `istota email probe` tests the mail server",
            scope=DEPLOYMENT,
        )
    remedies = []
    if throttled:
        remedies.append(
            "Mail over [email.alias] max_filed_per_alias_per_hour is discarded. The alias's owner can turn "
            "it off in Settings > Email, or the limit can be raised."
        )
    if unknown + ended >= _ALIAS_FLOOD_PER_DAY:
        remedies.append(
            "Much of the mail is to addresses not in use, and other mail waits behind it. Have the mail "
            "server refuse spam for the domain."
        )
    return CheckResult(
        name, WARN if remedies else OK, detail, remedy=" ".join(remedies), scope=DEPLOYMENT,
    )


def check_email_alias_feeds(config: "Config", probe: bool) -> CheckResult:
    """Whether the feeds of every address whose mail is read as feeds are there.

    The address is in the framework database and its source in the user's
    feeds.db, so a feeds.db restored from before the source leaves the address
    taking mail that nothing reads. Names users, never an address.
    """
    import sqlite3
    from contextlib import closing

    name = "email.alias_feeds"
    gate = _catchall_gate(name, config)
    if gate is not None:
        return gate
    try:
        with closing(sqlite_util.connect_read_only(config.db_path)) as conn:
            conn.row_factory = sqlite3.Row  # what `is_module_enabled` reads by name
            addresses: dict[str, list[str]] = {}
            for user_id, token in conn.execute(
                "SELECT user_id, feed_ref FROM email_aliases "
                "WHERE purpose = 'feed' AND status = 'live' ORDER BY user_id"
            ):
                addresses.setdefault(user_id, []).append(token)
            feeds_off = {
                user_id for user_id in addresses
                if not config.is_module_enabled(user_id, "feeds", conn=conn)
            }
            unread = conn.execute(
                "SELECT COUNT(*) FROM processed_emails WHERE routing_method = 'alias_feed_unavailable' "
                "AND processed_at > datetime('now', '-1 day')"
            ).fetchone()[0]
    except Exception as exc:  # noqa: BLE001 - a check never raises
        return CheckResult(
            name, WARN, f"the aliases could not be read: {type(exc).__name__}",
            remedy=_ALIAS_DB_REMEDY, scope=DEPLOYMENT,
        )

    problems, remedies = [], []
    for user_id, tokens in addresses.items():
        if user_id not in config.users:
            continue  # `email.alias_volume` counts that mail
        if user_id in feeds_off:
            problems.append(f"{len(tokens)} address(es) of user {user_id!r} are for feeds, with Feeds off")
            remedies.append("Turn Feeds on in the user's Settings > Preferences, or the address off.")
            continue
        try:
            # Here, since it needs the `feeds` extra, which an install may lack.
            from istota.feeds.alias_mail import source_tokens

            known = source_tokens(config, user_id)
        except Exception as exc:  # noqa: BLE001 - one user's file says nothing of another's
            problems.append(f"the feeds of user {user_id!r} could not be read: {type(exc).__name__}")
            remedies.append(
                "Check who owns that user's feeds.db, and restore it from a snapshot if it is "
                "damaged (`python -m istota.maintenance.db_restore`)."
            )
            continue
        gone = sum(token not in known for token in tokens)
        if gone:
            problems.append(f"{gone} address(es) of user {user_id!r} are for feeds that are gone")
            remedies.append(
                "An address without its feeds cannot be used again: the user turns it off in "
                "Settings > Email and makes another in the Feeds settings."
            )
    if unread:
        problems.append(f"{unread} mail(s) in the last day were to an address without its feeds")
        remedies.append("That mail was not read, and is in the bot's mailbox.")
    if problems:
        return CheckResult(
            name, WARN, "; ".join(problems), remedy=" ".join(dict.fromkeys(remedies)), scope=DEPLOYMENT,
        )
    count = sum(map(len, addresses.values()))
    return CheckResult(
        name, OK, f"{count} address(es) are read as feeds, each with its feeds" if count
        else "no address is read as feeds", scope=DEPLOYMENT,
    )


def check_mail_connect_verified(config: "Config", probe: bool) -> CheckResult:
    """Whether the context every IMAP and SMTP connection uses verifies the server.

    `istota.mail.connect.tls_context` is the one context, handed to all four
    TLS paths (ISSUE-798). This builds it and reads the two settings that make
    it a check: a context that is not ``CERT_REQUIRED`` with ``check_hostname``
    hands the mailbox password to whoever answers. Spawns nothing.
    """
    import ssl

    name = "mail.connect_verified"
    try:
        from istota.mail import connect

        context = connect.tls_context()
    except Exception as exc:  # noqa: BLE001 - a check never raises
        return CheckResult(
            name, FAIL, f"the mail TLS context could not be built ({type(exc).__name__})",
            remedy="Check the image's OpenSSL and certificate store.", scope=IMAGE,
        )
    if context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname:
        return CheckResult(
            name, OK, "IMAP and SMTP connections verify the server's certificate and name",
            scope=IMAGE,
        )
    return CheckResult(
        name, FAIL,
        "IMAP and SMTP connections would not verify the server's certificate and name",
        remedy="Restore `istota.mail.connect.tls_context` to ssl.create_default_context().",
        scope=IMAGE,
    )


def check_mail_account_isolation(config: "Config", probe: bool) -> CheckResult:
    """Whether one user's task is kept away from another's mail passwords.

    The passwords of the mail accounts users connect are in the secrets store,
    and reach a task only over the skill proxy's private channel. Without an
    effective sandbox a task's shell runs as the daemon's user, which is the
    exposure ``security.credential_isolation`` reports for the vault.
    """
    name = "mail.account_isolation"
    if not config.mail_accounts.enabled:
        return CheckResult(name, SKIP, "[mail_accounts] is off")
    if len(config.users) <= 1:
        return CheckResult(name, OK, "one user; no other user's mail accounts to reach")
    effective, why = _deployment_sandboxing(config, probe)
    if effective:
        return CheckResult(name, OK, "users' mail account passwords are separated by the sandbox")
    if effective is None:
        return CheckResult(
            name, WARN, "mail account isolation could not be established: " + why,
            remedy="Run `istota doctor --only mail.account_isolation` on the host.",
        )
    return CheckResult(
        name, WARN,
        "users can connect mail accounts, and tasks run without a sandbox here, so "
        "a task's shell runs as the daemon's user and could reach another user's "
        "mail account passwords",
        remedy="Run istota with a working sandbox, or set `[mail_accounts] enabled = false`.",
    )


def check_sharing_ics_feeds(config: "Config", probe: bool) -> CheckResult:
    """How the ICS feeds users shared with Istota are doing, as counts by state.

    Never a URL, a host or a calendar's name: the address is a bearer secret
    and the rest belongs to the user. WARNs when there are feeds and none of
    them is answering, which points at the daemon's own egress (or a
    `[private_hosts]` grant to `sharing`) rather than at one provider.

    Also WARNs when invitations for Istota's own calendar go out by mail and
    `[email] authserv_id` is unset: the user's answers are then consumed and
    never applied (`sharing.itip.apply_reply`). Counted over users who have
    events and have not chosen the feed, so an install not using the calendar
    is not told about it.
    """
    name = "sharing.ics_feeds"
    db_path = Path(config.db_path)
    if not db_path.exists():
        return CheckResult(name, SKIP, f"no framework database at {db_path}")
    check_replies = bool(config.email.enabled) and not (config.email.authserv_id or "").strip()
    inviting = 0
    try:
        conn = sqlite_util.connect_read_only(db_path)
        try:
            rows = conn.execute(
                "SELECT state, COUNT(*) FROM shared_sources WHERE kind = 'ics_feed'"
                " GROUP BY state"
            ).fetchall()
            if check_replies:
                inviting = conn.execute(
                    "SELECT COUNT(DISTINCT e.user_id) FROM istota_events e"
                    " LEFT JOIN user_profiles p ON p.user_id = e.user_id"
                    " WHERE COALESCE(p.calendar_delivery, 'invite') != 'feed'"
                ).fetchone()[0]
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - a check never raises
        return CheckResult(
            name, WARN, f"could not read the shared sources ({type(exc).__name__})",
            remedy=(
                "Check `runtime.framework_db`; a missing table means the "
                "database has not been migrated, which `istota init` does."
            ),
        )
    counts = {state: count for state, count in rows}
    active, failing = counts.get("active", 0), counts.get("error", 0)
    if inviting:
        return CheckResult(
            name, WARN,
            f"{inviting} user(s) get calendar invitations by mail, and `[email] authserv_id` "
            "is not set, so their accept or decline is never recorded",
            remedy=(
                "Set `[email] authserv_id` to your mail server's authserv-id (the name "
                "before the first `;` in the Authentication-Results it stamps)."
            ),
        )
    if not active and not failing:
        return CheckResult(name, OK, "no calendar feeds are subscribed")
    detail = f"{active} calendar feed(s) answering, {failing} failing"
    if failing and not active:
        return CheckResult(
            name, WARN, detail + "; none is answering",
            remedy=(
                "Check that the daemon can reach the internet over https; a feed "
                "on an internal host needs `[private_hosts] \"<host>\" = [\"sharing\"]`."
            ),
        )
    return CheckResult(name, OK, detail)


def check_user_service_addresses(config: "Config", probe: bool, *, resolve=None) -> CheckResult:
    """Whether a user's ntfy or Karakeep server is on an address that needs a grant.

    Reads each stored address through `sandbox.service_http`, the rule the
    requests go by. Nothing is sent to a server; ``probe=False`` looks up no
    name either, so it judges IP addresses alone. The host is in the detail
    because the operator has to write it in `[private_hosts]`; the user, the
    path and the topic are not. ``resolve`` is a test seam.
    """
    from istota.credentials import store as secrets_store
    from istota.sandbox import net_guard, service_http

    name = "services.user_addresses"
    db_path = Path(config.db_path)
    if not db_path.exists():
        return CheckResult(name, SKIP, f"no framework database at {db_path}")
    if not secrets_store.secret_key_available():
        return CheckResult(
            name, SKIP, "the stored addresses cannot be read without ISTOTA_SECRET_KEY",
        )
    if not probe:
        def resolve(host, port):
            return []
    try:
        conn = sqlite_util.connect_read_only(db_path)
        try:
            rows = conn.execute(
                "SELECT user_id, service, key FROM secrets ORDER BY user_id, service"
            ).fetchall()
        finally:
            conn.close()
        stored: dict[str, set[str]] = {}
        for consumer, address in service_http.ADDRESSES.items():
            for user_id, service, key in rows:
                if (service, key) == address:
                    value = secrets_store.get_secret(db_path, user_id, service, key, touch=False)
                    if value:
                        stored.setdefault(consumer, set()).add(value)
        refused: dict[str, set[str]] = {}
        malformed = 0
        for consumer, values in stored.items():
            for value in sorted(values):
                try:
                    host = service_http.host_of(service_http.base_url(value))
                except service_http.ServiceError:
                    malformed += 1
                    continue
                if service_http.address_problem(
                    value, consumer=consumer,
                    private_hosts=getattr(config, consumer).private_hosts,
                    resolve=resolve or net_guard.resolve_host,
                ):
                    refused.setdefault(host, set()).add(consumer)
    except Exception as exc:  # noqa: BLE001 - a check never raises
        return CheckResult(
            name, WARN, f"could not read the stored addresses ({type(exc).__name__})",
            remedy=(
                "Check `runtime.framework_db`; a missing table means the "
                "database has not been migrated, which `istota init` does."
            ),
        )
    count = sum(len(values) for values in stored.values())
    if not count:
        return CheckResult(name, OK, "no user has an ntfy or Karakeep server of their own")
    if not refused and not malformed:
        looked = "" if probe else " (names not looked up)"
        return CheckResult(name, OK, f"{count} ntfy and Karakeep server(s) allowed{looked}")
    details, remedies = [], []
    if refused:
        lines = [service_http.grant_line(host, *sorted(named))
                 for host, named in sorted(refused.items())]
        details.append(
            f"{len(refused)} ntfy or Karakeep server(s) of users are on a private address with "
            "no grant, so nothing is sent to them"
        )
        remedies.append(
            "If you trust the server, add below [private_hosts] in config.toml: "
            + ", ".join(lines) + ". For a host already there, add the name to its list."
        )
    if malformed:
        details.append(f"{malformed} stored ntfy or Karakeep address(es) cannot be used")
        remedies.append(
            "The user enters the address again in Settings > Connections: http:// or https://, "
            "without a user name, ? or #."
        )
    return CheckResult(name, WARN, "; ".join(details), remedy=" ".join(remedies))


def check_i18n_catalog(config: "Config", probe: bool) -> CheckResult:
    """How far the string catalog is translated into each language in use.

    A survey, no repair: counts per language from `i18n.store.summary`, never a
    translation, since this reaches the boot log and the admin Health pane.
    Strings not yet tried, or failed and still to be retried, are the job's
    work in progress and stay OK. WARN only for strings the job gave up on
    (`MAX_ATTEMPTS` reached), which go out in English until the English
    changes or an admin acts; an admin's own rejection is counted, not warned.
    """
    from istota.i18n import languages, store

    name = "i18n.catalog"
    if not config.i18n.enabled:
        return CheckResult(name, SKIP, "[i18n] enabled is false; everyone reads English")
    db_path = Path(config.db_path)
    if not db_path.exists():
        return CheckResult(name, SKIP, f"no framework database at {db_path}")
    try:
        conn = sqlite_util.connect_read_only(db_path)
        try:
            in_use = languages.in_use(conn, config)
            summaries = {tag: store.summary(conn, tag) for tag in in_use}
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - a check never raises
        return CheckResult(
            name, WARN, f"could not read the string catalog ({type(exc).__name__})",
            remedy=("Check `runtime.framework_db`; a missing table means the "
                    "database has not been migrated, which `istota init` does."),
        )
    if not summaries:
        return CheckResult(name, SKIP, "no user has chosen a language other than English")
    parts = []
    stuck = 0
    for tag, counts in summaries.items():
        stuck += counts["stuck"]
        parts.append(
            f"{tag}: {counts['ok']} ok, {counts['rejected']} rejected, "
            f"{counts['failed']} failed, {counts['pending']} not yet tried"
        )
    detail = "; ".join(parts)
    if stuck:
        return CheckResult(
            name, WARN,
            f"{stuck} string(s) will not be translated again and go out in English ({detail})",
            remedy=("Open Admin, Languages to write those translations by hand, or ask for "
                    "them to be translated again."),
        )
    return CheckResult(name, OK, detail)


def check_document_languages(config: "Config", probe: bool) -> CheckResult:
    """Whether Tesseract has data for each language text may have to be read in.

    That is each user's document languages, and `[i18n] languages`, which a
    user who chose none is read in. A missing one is read with the others and
    English, so letters come out wrong and nothing else says why.
    """
    from istota.i18n import document_languages, languages
    from istota.user_profiles import stored_document_languages

    name = "runtime.document_languages"
    if shutil.which("tesseract") is None:
        return CheckResult(name, SKIP, "Tesseract is not installed, so no text is read from pictures")
    found = document_languages.installed()
    if found is None:
        return CheckResult(
            name, WARN, "`tesseract --list-langs` does not answer, so pictures are read as English",
            remedy="Run `tesseract --list-langs` as the user Istota runs as; it prints the error.",
        )
    missing: dict[str, int] = {}
    if config.i18n.enabled:
        for tag in document_languages.canonical_all(languages.allowed(config)):
            if not found.code(tag):
                missing[tag] = 0
    db_path = Path(config.db_path)
    if db_path.exists():
        try:
            conn = sqlite_util.connect_read_only(db_path)
            try:
                users = [row[0] for row in conn.execute(
                    "SELECT user_id FROM user_profiles WHERE document_languages != '[]'",
                )]
                for user_id in users:
                    for tag in document_languages.readable(stored_document_languages(conn, user_id)):
                        if not found.code(tag):
                            missing[tag] = missing.get(tag, 0) + 1
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 - a check never raises
            return CheckResult(
                name, WARN, f"could not read the document languages ({type(exc).__name__})",
                remedy=("Check `runtime.framework_db`; a missing column means the "
                        "database has not been migrated, which `istota init` does."),
            )
    if not missing:
        return CheckResult(name, OK, f"{len(found.by_tag)} languages are installed, among them each one in use")
    named = ", ".join(
        f"{tag} ({count} user{'s' if count != 1 else ''})" if count else tag
        for tag, count in sorted(missing.items())
    )
    return CheckResult(
        name, WARN, f"no Tesseract data for {named}; text in these is read as English",
        remedy=(
            "The stack's image has every language of Debian's packages. Elsewhere, install the "
            "Tesseract package for the language, or take it off the list."
        ),
    )


def check_egress_open_jobs(config: "Config", probe: bool) -> CheckResult:
    """How many scheduled jobs still run with full access.

    The migration brings every existing job in on `open`, and such a job keeps H-2
    open until its owner narrows it. A disabled or suspended job runs nothing, so it
    is a note and not a warning. Counts: a job name is the user's and is
    model-writable, and this report reaches an admin page.
    """
    import sqlite3

    from istota.rooms import egress

    name = "security.egress_open_jobs"
    if config.security.scheduled_job_max_unapproved == "full":
        return CheckResult(
            name, WARN,
            "[security] scheduled_job_max_unapproved is full, so every scheduled job runs "
            "with full access and instructions it reads can send private data to any "
            "public host",
            remedy=(
                'Set scheduled_job_max_unapproved = "public" to keep a job that holds private '
                "data to what its owner approved in Settings, Scheduled jobs."
            ),
        )
    db_path = Path(config.db_path)
    if not db_path.exists():
        return CheckResult(name, SKIP, f"no framework database at {db_path}")
    try:
        conn = sqlite_util.connect_read_only(db_path)
        try:
            conn.row_factory = sqlite3.Row
            count, stopped = egress.open_job_counts(conn)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - a check never raises
        return CheckResult(
            name, WARN, f"could not read the scheduled jobs ({type(exc).__name__})",
            remedy=(
                "Check `runtime.framework_db`; a missing table means the "
                "database has not been migrated, which `istota init` does."
            ),
        )
    stopped_note = (
        f"; {stopped} disabled or suspended job(s) hold full access for when they run again"
        if stopped else ""
    )
    if not count:
        return CheckResult(name, OK, f"no scheduled job runs with full access{stopped_note}")
    return CheckResult(
        name, WARN,
        f"{count} scheduled job(s) run with full access, so instructions a job reads "
        f"can send private data to any public host{stopped_note}",
        remedy=(
            "Each job's owner can narrow it in Settings, Scheduled jobs, by removing "
            "Full access and adding the hosts it needs."
        ),
    )


def _fetch_ocm_discovery(url: str) -> tuple[int, dict | None]:
    """GET istota's own discovery document from outside: the status and the JSON object, if any."""
    import httpx

    response = httpx.get(url, timeout=10.0, follow_redirects=False,
                         headers={"Accept": "application/json"})
    try:
        document = response.json()
    except ValueError:
        document = None
    return response.status_code, document if isinstance(document, dict) else None


def check_sharing_ocm(config: "Config", probe: bool) -> CheckResult:
    """Whether a remote server can reach istota's OCM receiver.

    SKIPs while `[sharing.ocm] enabled` is off. FAILs when the site's link name
    is unset or a loopback name (the `local` ingress with no public name, which
    no remote server can reach), or is the host of `[nextcloud] url`, whose OCM
    it would shadow. Under `probe=True` it fetches `https://<link name>/ocm-provider/`,
    the path Nextcloud reads, and FAILs unless the answer is istota's own
    document, so an nginx or proxy in front that answers something else is
    caught. A probe failure names the exception type only.
    """
    from urllib.parse import urlsplit

    name = "sharing.ocm"
    if not config.sharing.ocm.enabled:
        return CheckResult(name, SKIP, "OCM receiving is off")
    hostname = (config.site.link_hostname or "").strip()
    setting = "`[site] public_hostname`" if config.site.public_hostname else "`[site] hostname`"
    if not hostname:
        return CheckResult(
            name, FAIL, "OCM receiving is on and `[site] hostname` is not set",
            remedy="Set `[site] hostname` to the public name istota is served on.",
        )
    host = urlsplit(f"//{hostname}").hostname or ""
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost"):
        return CheckResult(
            name, FAIL,
            f"{setting} is {hostname}, which no remote server can reach",
            remedy=(
                "OCM needs both servers to reach each other over https. Give this install a "
                "public address with `istota-stack public-address`, or turn "
                "`[sharing.ocm] enabled` off."
            ),
        )
    if config.nextcloud.url and host == urlsplit(config.nextcloud.url).hostname:
        return CheckResult(
            name, FAIL, f"{setting} is the host of `[nextcloud] url`",
            remedy="Serve istota on a host of its own, or turn `[sharing.ocm] enabled` off.",
        )
    url = f"https://{hostname}/ocm-provider/"
    if not probe:
        return CheckResult(name, OK, f"served at {url} (not fetched)")
    from istota.sharing import ocm

    expected = ocm.discovery_document(config)
    try:
        status, document = _fetch_ocm_discovery(url)
    except Exception as exc:  # noqa: BLE001 - a check never raises
        return CheckResult(
            name, FAIL, f"could not fetch {url} ({type(exc).__name__})",
            remedy=f"Check DNS and the certificate for {setting}, and that nginx is up.",
        )
    if status != 200 or document is None or document.get("endPoint") != expected["endPoint"] \
            or document.get("provider") != expected["provider"] or not document.get("apiVersion"):
        return CheckResult(
            name, FAIL, f"{url} did not answer with istota's discovery document (HTTP {status})",
            remedy=(
                "Something in front of istota answers that path; route `/ocm-provider/`, "
                "`/.well-known/ocm` and `/ocm/` to the stack's nginx."
            ),
        )
    return CheckResult(name, OK, f"{url} answers with istota's discovery document")


def check_email_address_uniqueness(config: "Config", probe: bool) -> CheckResult:
    """Whether any email address is held by more than one user.

    `find_user_by_email` returns the first holder, so a shared address routes
    one user's mail to another's tasks. The web and CLI writers refuse a *new*
    duplicate (`user_profiles.find_identity_conflicts`) but let a stored one be
    resubmitted, so a deployment carrying one from before that rule keeps it
    until an operator acts, and this is where it is named. Holders are
    `user_profiles.email_addresses` and `web_auth_identities.email` alike, read
    through `user_profiles.duplicate_email_addresses` rather than a second copy
    of the rule. The addresses and user ids are in the detail on purpose: the
    audience is an operator, and a count would not say what to fix.
    """
    import sqlite3

    from istota import user_profiles

    name = "users.email_address_uniqueness"
    db_path = Path(config.db_path)
    if not db_path.exists():
        return CheckResult(
            name, SKIP, f"no framework database at {db_path}", scope=DEPLOYMENT,
        )
    try:
        conn = sqlite_util.connect_read_only(db_path)
        try:
            conn.row_factory = sqlite3.Row
            duplicates = user_profiles.duplicate_email_addresses(conn)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - a check never raises
        return CheckResult(
            name, WARN, f"could not read the user tables: {exc}",
            remedy=(
                "Check `runtime.framework_db`, which reports on the database "
                "itself; this check reads it and nothing else."
            ),
            scope=DEPLOYMENT,
        )
    if not duplicates:
        return CheckResult(
            name, OK, "every email address belongs to one user", scope=DEPLOYMENT,
        )
    items = list(duplicates.items())
    shown = "; ".join(
        f"{address} ({', '.join(holders)})"
        for address, holders in items[:_DUPLICATE_ADDRESSES_SHOWN]
    )
    if len(items) > _DUPLICATE_ADDRESSES_SHOWN:
        shown += f"; and {len(items) - _DUPLICATE_ADDRESSES_SHOWN} more"
    return CheckResult(
        name, WARN,
        f"{len(items)} address(es) held by more than one user: {shown}",
        remedy=(
            "Remove each address from all but one holder. A routing address "
            "goes from that user's settings, or from their profile in the "
            "deployment's settings plan, or the next "
            "deploy restores it; a holder marked (login) changes or removes "
            "the login on the admin Users page or with `istota auth remove`. "
            "Mail to a shared address routes to whichever holder is found first."
        ),
        scope=DEPLOYMENT,
    )


_UNMONITORED_SHOWN = 10


def check_unmonitored_accounts(config: "Config", probe: bool) -> CheckResult | list[CheckResult]:
    """Accounts nobody reads (`answers_to`) whose notices or new senders' mail go nowhere.

    WARNs for one that answers to nobody who could read for it, one the setting
    is stored for and not in force (an admin account, or a value that names
    nobody), and, with email on, one that holds a new sender's mail for a yes,
    since that mail is dropped when the hold times out, and one set to send from
    its own address whose mail still leaves from the bot's. Accounts are named, as
    the operator has to know which; nothing else about them is. No result at all
    on an install without such an account.
    """
    import sqlite3
    from contextlib import closing

    from istota.mail import ownership
    from istota.mail.correspondence import answers_unknown_senders
    from istota.notifications import keepers

    name = "accounts.unmonitored"
    if not Path(config.db_path).exists():
        return CheckResult(name, SKIP, f"no framework database at {config.db_path}")
    problems = []
    try:
        with closing(sqlite_util.connect_read_only(config.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            accounts = keepers.accounts_with_the_setting(conn)
            for account in accounts:
                keeping = keepers.keeping_for(conn, config, account)
                if keeping is None:
                    problems.append(
                        f"{account} is an admin, so the setting does nothing" if config.is_admin(account)
                        else f"{account} answers to neither a user nor a group, so the setting does nothing"
                    )
                    continue
                if not keeping.members:
                    problems.append(
                        f"nobody receives the notices of {account}, which go to "
                        f"{keepers.why_nobody(conn, config, keeping)}"
                    )
                if config.email.enabled and not answers_unknown_senders(config, account):
                    problems.append(f"{account} does not answer unknown senders, so their mail waits for a yes")
            own_address = keepers.own_address_accounts(conn) if config.email.enabled else []
            for account in own_address:
                if not keepers.is_kept(conn, config, account):
                    reason = "its own user reads it"
                else:
                    reason = ownership.no_user_address_reason(config, conn, account)
                if reason:
                    problems.append(f"{account} is set to send from its own address, with no effect: {reason}")
    except Exception as exc:  # noqa: BLE001 - a check never raises
        return CheckResult(
            name, WARN, f"could not read the accounts ({type(exc).__name__})",
            remedy="Check `runtime.framework_db`, which reports on the database itself.",
        )
    if not accounts and not problems:
        return []
    if not problems:
        return CheckResult(name, OK, f"{len(accounts)} account(s) nobody reads, each with somebody who receives its notices")
    shown = "; ".join(problems[:_UNMONITORED_SHOWN])
    if len(problems) > _UNMONITORED_SHOWN:
        shown += f"; and {len(problems) - _UNMONITORED_SHOWN} more"
    return CheckResult(
        name, WARN, shown,
        remedy=(
            "On Admin > Users, choose an enabled user or a group with members for the account to answer to, "
            "or clear the setting on an admin account. For a public address, turn on answering unknown "
            "senders for the account: mail that waits is dropped when the confirmation times out. "
            "Sending from the account's own address needs [email] catchall_domain and send_as."
        ),
    )


def check_bare_metal_import(config: "Config", probe: bool) -> CheckResult:
    """Whether this install was imported from a bare-metal one, and as what.

    ``istota migrate import-bare-metal`` records the source host, its release,
    the export and import times and whether the import was a rehearsal, in the
    reserved ``_migration`` namespace. A rehearsal copy holds production
    credentials and every user's data with its pollers switched off, so it is
    a WARN on every run: the one place an operator looking at the install sees
    that it must never take traffic and must be deleted afterwards. Hostnames
    are in the detail on purpose; the audience is an operator. Reads only.
    """
    import sqlite3

    from istota.maintenance import bare_metal_import as bmi

    name = "runtime.bare_metal_import"
    db_path = Path(config.db_path)
    if not db_path.exists():
        return CheckResult(name, SKIP, f"no framework database at {db_path}", scope=DEPLOYMENT)
    try:
        record = bmi.read_record(db_path)
    except (sqlite3.Error, ValueError) as exc:
        return CheckResult(
            name, WARN, f"could not read the import record: {exc}",
            remedy=(
                "Check `runtime.framework_db`. The record is the "
                f"`{bmi.MIGRATION_NAMESPACE}`/`{bmi.RECORD_KEY}` row in `shared_kv`."
            ),
            scope=DEPLOYMENT,
        )
    if record is None:
        return CheckResult(name, SKIP, "not imported from a bare-metal install", scope=DEPLOYMENT)

    def field(key: str) -> str:
        return " ".join(str(record.get(key) or "?").split())[:120]

    source = (
        f"from {field('source_host')} ({field('source_release')}, "
        f"{field('export_mode')} export at {field('exported_at')}), "
        f"imported at {field('imported_at')}"
    )
    if record.get("rehearsal") is True:
        return CheckResult(
            name, WARN, f"a rehearsal copy {source}",
            remedy=(
                "This install holds the source's credentials and data with its "
                "pollers and transports switched off. Never point the upstream "
                "proxy or a webhook at it, and delete it when the rehearsal is done. "
                "The real cutover imports a fresh export without --rehearsal."
            ),
            scope=DEPLOYMENT,
        )
    return CheckResult(name, OK, f"imported {source}", scope=DEPLOYMENT)


def check_operator_persona(config: "Config", probe: bool) -> CheckResult:
    """Which persona is in force, and whether anything about it needs a hand.

    The operator's ``{root}/PERSONA.md`` is the one persona for every task,
    synced from the shipped ``config/persona.md`` by the conffile rule
    (``prompts.persona``). Nothing else says when that sync has left something
    for a person: a shipped file the sync cannot read (which can leave no
    persona at all), a ``PERSONA.md.shipped`` waiting to be merged, an operator
    file the prompt path refuses (so an older copy is quietly in force),
    per-user copies ``istota init`` has not retired yet, and per-user
    ``PERSONA.md`` entries that are not regular files, which ``init`` refuses
    and only a person can remove.

    **Counts, never user ids or file contents**, on the vault check's reasoning:
    the result reaches the boot log and the admin Health pane, read by every
    admin. Never FAIL: a per-user folder is writable from its owner's sandbox,
    so anything counted there is a state a task can produce on demand, and
    nothing here stops a task from running. Reads only, through the hardened
    leaf read and the retirement's own walk; no process, so ``probe`` is unused.
    """
    name = "config.operator_persona"
    try:
        from istota.maintenance import persona_retire  # noqa: PLC0415 - heavy import graph
        from istota.prompts import persona  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001 - a check never raises
        return CheckResult(name, SKIP, f"the persona module could not be loaded: {exc}")

    try:
        return _operator_persona_result(config, name, persona, persona_retire)
    except Exception as exc:  # noqa: BLE001 - a raise would become an alerting FAIL
        return CheckResult(
            name, WARN, f"the persona state could not be read ({type(exc).__name__})",
            remedy="Run `istota doctor --only config.operator_persona` and read the log.",
        )


def _operator_persona_result(config: "Config", name: str, persona, persona_retire) -> CheckResult:
    path = persona.operator_persona_path(config)
    if path is None:
        return CheckResult(name, SKIP, "no file root; the shipped persona is in force")
    root = path.parent
    try:
        root_ok = root.is_dir()
    except OSError:
        root_ok = False
    if not root_ok:
        return CheckResult(
            name, WARN,
            f"{root} is not a directory; the last good copy, or the shipped persona, is in force",
            remedy=(
                "Check the file root's mount (see `runtime.mount_liveness`). "
                "The operator persona syncs again once it is reachable."
            ),
        )

    warnings: list[tuple[str, str]] = []
    notes: list[str] = []

    # Read once, up front: the sync refuses without it, and it is the prompt
    # path's last fallback, so its absence can leave no persona at all.
    shipped_path = persona.shipped_persona_path(config)
    try:
        shipped_digest = persona.persona_digest(shipped_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        shipped_digest = None
    if shipped_digest is None:
        warnings.append((
            f"the shipped persona {shipped_path} is unreadable, so the sync refuses",
            f"Restore {shipped_path} from the checkout (`git checkout -- config/persona.md`).",
        ))

    def fallback() -> str:
        """What the prompt path falls back to when the operator file gives nothing."""
        if shipped_digest is not None:
            return "the last good copy, or else the shipped persona, is in force"
        if persona.read_last_good(config) is not None:
            return "the last good copy is in force"
        return "no persona is in force"

    text, reason, present = persona.read_operator_file(path)
    if reason is not None:
        from .skills._loader import OVERLAY_UNREADABLY_LARGE  # noqa: PLC0415

        if reason == OVERLAY_UNREADABLY_LARGE:
            try:
                reason = f"{os.lstat(path).st_size} bytes, over {persona.PERSONA_MAX_BYTES}"
            except OSError:
                pass
        warnings.append((
            f"{persona.PERSONA_FILENAME} refused ({reason}); {fallback()}",
            f"Make {path} a plain UTF-8 file under "
            f"{persona.PERSONA_MAX_BYTES // 1024} KiB, not a link or a pipe.",
        ))
        state = None
    elif not present:
        state = f"no operator file yet; {fallback()} until the next sync writes one"
    elif not text.strip():
        if shipped_digest is None:
            state = "operator file empty and the shipped persona unreadable; no persona is in force"
        else:
            state = "operator file empty; shipped persona in force"
    elif persona.is_shipped(text):
        state = "operator file follows the shipped persona"
        if shipped_digest is not None and persona.persona_digest(text) != shipped_digest:
            state = "operator file is an older shipped version; the next sync upgrades it"
    else:
        state = "operator file is edited and kept"

    beside = root / (persona.PERSONA_FILENAME + persona.SHIPPED_SUFFIX)
    if os.path.lexists(beside):
        if reason is None and present and text.strip() and persona.is_shipped(text):
            # Not an edit to merge: the next sync removes it.
            notes.append(f"{beside.name} is stale and the next sync removes it")
        elif reason is None and (not present or not text.strip()):
            # The sync neither merges into nor removes beside a missing or
            # empty operator file, so only a person clears it.
            warnings.append((
                f"{beside.name} is left over beside no edited operator file",
                f"Delete {beside.name} in {root}.",
            ))
        else:
            warnings.append((
                "the shipped persona changed since your edit",
                f"Compare {beside.name} with {persona.PERSONA_FILENAME} in {root}, "
                f"and delete {beside.name} when merged.",
            ))

    census = persona_retire.census_user_personas(config)
    if census.remaining:
        warnings.append((
            f"{census.remaining} user(s) still have a {config.bot_dir_name}/config/"
            f"{persona.PERSONA_FILENAME}, which nothing reads",
            "Run `istota init`, which retires them.",
        ))
    if census.irregular:
        warnings.append((
            f"{census.irregular} user(s) have a {config.bot_dir_name}/config/"
            f"{persona.PERSONA_FILENAME} that is not a regular file",
            "Remove each by hand: `istota init` refuses a link, a pipe or a "
            "directory there and leaves it.",
        ))

    extras = notes + [f"{census.retired} retired per-user copy(ies)"]
    if census.unreadable:
        extras.append(
            f"{census.unreadable} user config folder(s) could not be opened, "
            "and `istota init` refuses those users"
        )
    tail = "; ".join(extras)

    if warnings:
        details = [d for d, _ in warnings]
        if state is not None:
            details.insert(0, state)
        return CheckResult(
            name, WARN,
            "; ".join(details) + f"; {tail}",
            remedy=" ".join(r for _, r in warnings),
        )
    return CheckResult(name, OK, f"{state}; {tail}")


def check_push_credentials(config: "Config", probe: bool) -> CheckResult:
    """Inspect only credential metadata; never open the signing key or send."""
    name = "push.credentials"
    try:
        push = config.push
        if not push.enabled:
            return CheckResult(name, SKIP, "Push notifications are disabled")
        if push.delivery == "relay":
            return CheckResult(name, SKIP, "Relay delivery uses no APNs key on this installation; see push.relay")
        if not all((push.apns_key_path, push.apns_key_id, push.apns_team_id, push.apns_topic)):
            return CheckResult(name, FAIL, "APNs configuration is incomplete", "Set the key path, key id, team id and topic in [push].")
        if importlib.util.find_spec("h2") is None:
            return CheckResult(name, FAIL, "HTTP/2 support is not installed", "Install the push extra with uv sync --extra push.")
        metadata = Path(push.apns_key_path).stat()
        if not stat.S_ISREG(metadata.st_mode):
            return CheckResult(name, FAIL, "APNs key is not a regular file", "Point apns_key_path at the signing key file.")
        if stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_uid != os.geteuid():
            return CheckResult(name, FAIL, "APNs key permissions or owner differ from the service account", "Set mode 0600 and make the service account the owner of the APNs key.")
        detail = "APNs key exists with mode 0600 and is owned by this service account"
        # Repair is a relay state; direct delivery sends to these devices regardless.
        left = _relay_repair_count(config)
        if left:
            detail += (f"; {left} device(s) still marked for repair from relay delivery are sent to "
                       "directly, and the mark clears when each registers again")
        return CheckResult(name, OK, detail)
    except Exception as exc:
        return CheckResult(name, FAIL, f"APNs key metadata unavailable ({type(exc).__name__})", "Install the signing key at apns_key_path, owned by the service account with mode 0600.")


def check_push_signing_key(config: "Config", probe: bool) -> CheckResult:
    """The private push key: a 0600 file this account owns that parses, with a matching `.pub`.

    Unlike ``push.credentials`` this one opens the key, since a key that does
    not parse is the failure that matters here. It reports only the key ID.
    """
    from istota.push import envelope

    name = "push.signing_key"
    push = config.push
    if not push.enabled:
        return CheckResult(name, SKIP, "Push notifications are disabled")
    if push.content != "private":
        return CheckResult(name, SKIP, "Private push is off ([push] content is legacy)")
    keygen = ("Run `istota push keygen` (with --force to replace a broken key; devices must then re-enroll). "
              "On the stack, run `istota-stack push-key create` on the VM (`import` restores a saved key), "
              "or, where the management role manages the stack, rerun its `istota_push` task.")
    path = Path(push.signing_key_path)
    try:
        metadata = path.stat()
    except OSError as exc:
        return CheckResult(name, FAIL, f"Push signing key unavailable ({type(exc).__name__})", keygen)
    if not stat.S_ISREG(metadata.st_mode):
        return CheckResult(name, FAIL, "Push signing key is not a regular file", "Point signing_key_path at the key file.")
    if stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_uid != os.geteuid():
        return CheckResult(name, FAIL, "Push signing key permissions or owner differ from the service account", "Set mode 0600 and make the service account the owner of the push signing key.")
    try:
        key = envelope.load_signing_key(path)
    except envelope.KeyFileError as exc:
        return CheckResult(name, FAIL, str(exc), keygen)
    try:
        published = envelope.load_public_key(envelope.public_key_path(path))
    except envelope.KeyFileError as exc:
        return CheckResult(name, FAIL, str(exc), "Restore the .pub file beside the key, or run `istota push keygen --force`.")
    raw = key.public_key().public_bytes_raw()
    if published != raw:
        return CheckResult(name, FAIL, "The push public key file does not match the signing key", "Restore the matching .pub file, or run `istota push keygen --force`.")
    return CheckResult(name, OK, f"Push signing key parses and matches its public key (key ID {envelope.key_id(raw)})")


def check_push_relay(config: "Config", probe: bool) -> CheckResult:
    """Relay delivery: the relay URL's shape, and under ``probe`` its ``/healthz``.

    The URL is the operator's own configured value, so it is shown, and the
    probe is a plain ``httpx.get`` with redirects off, as ``sharing.ocm``'s is.
    A relay that is down is an outage (WARN); one that answers the path with a
    redirect or a 4xx is a wrong URL (FAIL). Never the relay's body or the
    exception's text.
    """
    from istota.config import normalize_relay_url

    name = "push.relay"
    push = config.push
    if not push.enabled:
        return CheckResult(name, SKIP, "Push notifications are disabled")
    if push.delivery != "relay":
        return CheckResult(name, SKIP, "Push is delivered directly to APNs ([push] delivery is direct)")
    url_remedy = ("Set [push] relay_url (or ISTOTA_PUSH_RELAY_URL) to the relay's https:// base URL, "
                  "for example https://relay.example.com/istota.")
    try:
        normalized = normalize_relay_url(push.relay_url)
    except ValueError as exc:
        return CheckResult(name, FAIL, f"The relay URL is not usable: {exc}", url_remedy)
    if normalized != push.relay_url:
        return CheckResult(name, FAIL, "The relay URL is not in its normalized form", url_remedy)

    directory_problem = _relay_credentials_dir_problem(config)
    if directory_problem is not None and directory_problem.status == FAIL:
        return directory_problem

    notes = []
    remedies = []
    if directory_problem is not None:
        notes.append(directory_problem.detail)
        remedies.append(directory_problem.remedy)
    repair = _relay_repair_count(config, sender_key_id=_current_sender_key_id(config))
    if repair:
        notes.append(f"{repair} device(s) in repair: their relay route expired or was revoked, "
                     "their credential file is missing, or they enrolled under an older signing key")
        remedies.append("Each such device must enroll again from the app's notification settings. "
                        "A failed send that enrolling again does not fix, such as a relay refusal or "
                        "clock skew, leaves the device active and is counted by push.delivery.")
    pending = _relay_revocations_pending(config)
    if pending:
        notes.append(f"{pending} route revocation(s) still queued after a day")
        remedies.append("The relay has not accepted them; check that it is reachable from the daemon. "
                        "Each is retried with backoff for seven days, then left to lapse with its lease.")
    if any(value.strip() for value in (push.apns_key_path, push.apns_key_id, push.apns_team_id)):
        notes.append("APNs settings are set and ignored under relay delivery")
        remedies.append("Remove apns_key_path, apns_key_id and apns_team_id from [push]; "
                        "relay delivery does not read them.")

    if probe:
        import httpx

        try:
            response = httpx.get(f"{normalized}/healthz", timeout=push.relay_timeout_seconds,
                                 follow_redirects=False)
        except httpx.HTTPError as exc:
            return CheckResult(
                name, WARN, f"The relay at {normalized} did not answer ({type(exc).__name__})",
                "Check that the relay is running and that this host can reach it.",
            )
        status = response.status_code
        if status >= 500:
            return CheckResult(
                name, WARN, f"The relay at {normalized} answered /healthz with HTTP {status}",
                "The relay is unavailable; pushes are lost until it answers. Check the relay's status.",
            )
        if status != 200:
            return CheckResult(
                name, FAIL, f"The relay at {normalized} answered /healthz with HTTP {status}", url_remedy,
            )
        reached = f"Relay at {normalized} answers /healthz"
    else:
        reached = f"Relay delivery to {normalized} (not probed)"

    if notes:
        return CheckResult(name, WARN, f"{reached}; " + "; ".join(notes), " ".join(remedies))
    return CheckResult(name, OK, reached)


def _current_sender_key_id(config: "Config") -> str | None:
    """The push public key's ID, as the web's device list reads it; None when unreadable."""
    from istota.push import envelope

    try:
        raw = envelope.load_public_key(envelope.public_key_path(config.push.signing_key_path))
    except Exception:  # noqa: BLE001 — unreadable marks nothing stale, as in the device list
        return None
    return envelope.key_id(raw)


def _relay_repair_count(config: "Config", *, sender_key_id: str | None = None) -> int:
    """Devices that get no alerts under relay delivery until they register again.

    `devices.needs_repair`, the device list's rule: a row a relay result marked
    `repair`, and with `sender_key_id` an encrypted enrollment under another
    sender key. 0 with no database or no readable table.
    """
    from istota.push import devices

    conn = None
    try:
        db_path = Path(getattr(config, "db_path", "") or "")
        if not db_path.name or not db_path.exists():
            return 0
        conn = sqlite_util.connect_read_only(db_path)
        count = 0
        for row in conn.execute(
            "SELECT enrollment_state, private_content, encryption_public_key, sender_key_id FROM push_devices",
        ):
            device = {"enrollment_state": row[0], "private_content": row[1],
                      "encryption_public_key": row[2], "sender_key_id": row[3]}
            _, stale = devices.device_content("private", device, sender_key_id)
            if devices.needs_repair("relay", device, stale):
                count += 1
        return count
    except Exception:  # noqa: BLE001 — a check reports, it does not propagate
        logger.debug("push relay repair count failed", exc_info=True)
        return 0
    finally:
        if conn is not None:
            conn.close()


_DELIVERY_REMEDIES = {
    "relay_envelope_refused": (
        "relay_envelope_refused: the relay refused the sealed notification. Check that this server's clock "
        "is right; if it persists on one device, that device's relay route may have been enrolled for "
        "another encryption version, and enrolling it again from the app fixes that."
    ),
    "relay_envelope_expired": (
        "relay_envelope_expired: notifications aged past five minutes before they could be sent. Check "
        "the daemon log for slow push sweeps and that this server's clock did not jump."
    ),
    "BadTopic": "BadTopic: [push] apns_topic is not the app's bundle ID.",
    "InvalidProviderToken": ("InvalidProviderToken: APNs refused the provider token. Check [push] apns_key_id, "
                             "apns_team_id and the key file."),
}


def check_push_delivery(config: "Config", probe: bool) -> CheckResult:
    """Devices whose latest notification was not delivered, counted by the recorded error.

    `devices.record_result` clears `last_error` only when an alert is delivered
    and registration clears it, so a set `last_error` is the latest alert's
    outcome, with no timestamp needed. Devices `push.relay` counts as needing
    repair are left to it. Counts and reasons only, never a device, token or user.
    """
    from istota.push import devices

    name = "push.delivery"
    push = config.push
    if not push.enabled:
        return CheckResult(name, SKIP, "Push notifications are disabled")
    db_path = Path(getattr(config, "db_path", "") or "")
    if not db_path.name or not db_path.exists():
        return CheckResult(name, SKIP, "No database to read")
    sender_key_id = _current_sender_key_id(config) if push.delivery == "relay" else None
    conn = None
    try:
        conn = sqlite_util.connect_read_only(db_path)
        rows = conn.execute(
            "SELECT last_error, enrollment_state, private_content, encryption_public_key, sender_key_id "
            "FROM push_devices",
        ).fetchall()
    except Exception as exc:  # noqa: BLE001 — a check reports, it does not propagate
        return CheckResult(name, WARN, f"Could not read the push devices ({type(exc).__name__})",
                           "Check that the database is readable by the service account.")
    finally:
        if conn is not None:
            conn.close()
    failing: dict[str, int] = {}
    for row in rows:
        error = row[0]
        if not error:
            continue
        device = {"enrollment_state": row[1], "private_content": row[2],
                  "encryption_public_key": row[3], "sender_key_id": row[4]}
        _, stale = devices.device_content(push.content, device, sender_key_id)
        if devices.needs_repair(push.delivery, device, stale):
            continue
        failing[error] = failing.get(error, 0) + 1
    if not failing:
        return CheckResult(name, OK, f"No device's latest notification failed ({len(rows)} device(s))")
    total = sum(failing.values())
    counts = ", ".join(f"{error} ({count})" for error, count in sorted(failing.items()))
    remedies = ["Each clears when a notification to that device is delivered; the daemon log has a "
                "warning for each failed send."]
    seen = {error.rpartition(" ")[2] for error in failing}
    remedies.extend(text for reason, text in _DELIVERY_REMEDIES.items() if reason in seen)
    return CheckResult(name, WARN, f"{total} device(s) whose latest notification failed: {counts}",
                       " ".join(remedies))


def _relay_revocations_pending(config: "Config") -> int:
    """Queued relay revocations older than a day; 0 with no database or no readable table."""
    conn = None
    try:
        db_path = Path(getattr(config, "db_path", "") or "")
        if not db_path.name or not db_path.exists():
            return 0
        conn = sqlite_util.connect_read_only(db_path)
        return int(conn.execute(
            "SELECT COUNT(*) FROM push_relay_revocations WHERE created_at <= ?",
            (int(time.time()) - 86_400,),
        ).fetchone()[0])
    except Exception:  # noqa: BLE001 — a check reports, it does not propagate
        logger.debug("push relay revocation count failed", exc_info=True)
        return 0
    finally:
        if conn is not None:
            conn.close()


def _relay_credentials_dir_problem(config: "Config") -> CheckResult | None:
    """What is wrong with the directory holding relay send capabilities, if anything.

    Looser modes than 0700 on the directory or 0600 on a `.cap` file FAIL, since
    each file is a bearer credential for one device. A directory this process
    cannot write or create WARNs: the web process writes it at registration,
    and on the stack it runs as the same user under the same mounts.
    """
    from istota.push.devices import relay_credentials_dir

    name = "push.relay"
    directory = relay_credentials_dir(config)
    dir_remedy = ("Set [push] push_credentials_dir to a directory the web process can write, "
                  "outside the workspace, or create it with mode 0700.")
    try:
        info = os.lstat(directory)
    except FileNotFoundError:
        info = None
    except OSError as exc:
        return CheckResult(name, FAIL, f"Cannot read the push credentials directory {directory} "
                           f"({type(exc).__name__})", dir_remedy)
    if info is None:
        ancestor = directory.parent
        while not ancestor.exists() and ancestor != ancestor.parent:
            ancestor = ancestor.parent
        if not os.access(ancestor, os.W_OK):
            return CheckResult(name, WARN, f"The push credentials directory {directory} does not exist and "
                               f"{ancestor} is not writable, so no relay device can register", dir_remedy)
        return None
    if not stat.S_ISDIR(info.st_mode):
        return CheckResult(name, FAIL, f"The push credentials path {directory} is not a directory", dir_remedy)
    if stat.S_IMODE(info.st_mode) & 0o077:
        return CheckResult(name, FAIL, f"The push credentials directory {directory} has mode "
                           f"{stat.S_IMODE(info.st_mode):04o}", f"chmod 0700 {directory}")
    loose = []
    try:
        for entry in os.scandir(directory):
            if entry.name.endswith(".cap") and stat.S_IMODE(entry.stat(follow_symlinks=False).st_mode) & 0o077:
                loose.append(entry.name)
    except OSError as exc:
        return CheckResult(name, FAIL, f"Cannot list the push credentials directory {directory} "
                           f"({type(exc).__name__})", dir_remedy)
    if loose:
        return CheckResult(name, FAIL, f"{len(loose)} relay credential file(s) in {directory} are readable "
                           "by others", f"chmod 0600 {directory}/*.cap")
    if not os.access(directory, os.W_OK):
        return CheckResult(name, WARN, f"The push credentials directory {directory} is not writable, "
                           "so no relay device can register", dir_remedy)
    return None


# The name is part of the registry rather than only of the result, so `only=`
# can select *before* invoking. Filtering afterwards would mean running every
# check to discard most of them — which is exactly what the config-load path
# cannot afford.
CHECKS: tuple[tuple[str, Check], ...] = (
    ("push.credentials", check_push_credentials),
    ("push.signing_key", check_push_signing_key),
    ("push.relay", check_push_relay),
    ("push.delivery", check_push_delivery),
    ("runtime.platform", check_platform),
    ("runtime.bwrap", check_bwrap),
    ("runtime.model_cli", check_model_cli),
    ("runtime.gitleaks", check_gitleaks),
    ("runtime.gws", check_gws),
    ("runtime.native_brain", check_native_brain),
    ("models.cli_auth", check_cli_auth),
    ("models.catalogue", check_models_catalogue),
    ("runtime.pdf_tools", check_pdf_tools),
    ("memory.vector_search", check_memory_vector_search),
    ("runtime.speech_model", check_speech_model),
    ("runtime.framework_db", check_framework_db),
    ("runtime.task_failure_rate", check_task_failure_rate),
    ("runtime.writable_dirs", check_writable_dirs),
    ("runtime.mount_liveness", check_mount_liveness),
    ("nextcloud.rclone_rc", check_rclone_rc),
    ("runtime.workspace_xattr", check_workspace_xattr),
    ("runtime.workspace_mode", check_workspace_mode),
    ("runtime.egress_hold", check_egress_hold),
    ("runtime.egress_rules", check_egress_rules),
    ("runtime.vpn", check_vpn),
    ("runtime.workspace_disk", check_workspace_disk),
    ("runtime.data_disk", check_data_disk),
    ("backups.off_volume", check_backups_off_volume),
    ("backups.stack_files", check_backups_stack_files),
    ("runtime.session_log_dir", check_session_log_dir),
    ("runtime.task_control_dir", check_task_control_dir),
    ("runtime.bare_metal_import", check_bare_metal_import),
    ("runtime.subscription_usage", check_subscription_usage),
    ("runtime.model_execution", check_model_execution),
    ("security.skill_proxy", check_skill_proxy),
    ("security.sandbox_effective", check_sandbox_effective),
    ("security.cli_network", check_cli_network),
    ("security.task_cgroups", check_task_cgroups),
    ("security.linked_resource_binds", check_linked_resource_binds),
    ("security.sandbox_credentials", check_sandbox_credentials),
    ("security.proxy_peer_check", check_proxy_peer_check),
    ("security.credential_broker", check_credential_broker),
    ("security.skill_model_credential", check_skill_model_credential),
    ("security.secret_key", check_secret_key),
    ("security.admins", check_admins),
    ("security.key_separation", check_secret_key_separation),
    ("security.key_file_modes", check_key_file_modes),
    ("security.google_oauth_sealed", check_google_oauth_sealed),
    ("security.credential_library", check_credential_library),
    ("security.credential_isolation", check_credential_isolation),
    ("security.wallet", check_wallet),
    ("security.egress_open_jobs", check_egress_open_jobs),
    ("i18n.catalog", check_i18n_catalog),
    ("runtime.document_languages", check_document_languages),
    ("security.room_scope_confinement", check_room_scope_confinement),
    ("browser.api_token", check_browser_api_token),
    ("browser.chrome_version", check_browser_chrome_version),
    ("browser.challenge_presses", check_browser_challenge_presses),
    ("security.credential_backup", check_credential_backup),
    ("security.signup_tags", check_signup_tags),
    ("security.inline_credentials", check_inline_credentials),
    ("security.devbox_netfilter", check_devbox_netfilter),
    ("developer.forge_binaries", check_forge_binaries),
    ("developer.forge_config_drift", check_forge_config_drift),
    ("developer.forge_wrapper_shadowing", check_forge_wrapper_shadowing),
    ("developer.forge_policy", check_forge_policy),
    ("developer.forge_accounts", check_forge_accounts),
    ("developer.gitlab_reviewer", check_gitlab_reviewer),
    ("developer.forge_transport", check_forge_transport),
    ("developer.repos_layout", check_repos_layout),
    ("developer.container", check_developer_container),
    ("talk.signaling_reachable", check_signaling_reachable),
    ("talk.signaling_chat_relay", check_signaling_chat_relay),
    ("talk.signaling_auth", check_signaling_auth),
    ("talk.signaling_watchers", check_signaling_watchers),
    ("nextcloud.connection", check_nextcloud_connection),
    ("servarr.connection", check_servarr_connection),
    ("sharing.ics_feeds", check_sharing_ics_feeds),
    ("sharing.ocm", check_sharing_ocm),
    ("services.user_addresses", check_user_service_addresses),
    ("sms.common", check_sms_common),
    ("sms.twilio", check_sms_twilio),
    ("sms.telnyx", check_sms_telnyx),
    ("whatsapp.common", check_whatsapp_common),
    ("whatsapp.billing", check_whatsapp_billing),
    ("whatsapp.media_staging", check_whatsapp_media_staging),
    ("whatsapp.gif_decoder", check_whatsapp_gif_decoder),
    ("whatsapp.baileys_bridge", check_whatsapp_baileys_bridge),
    ("whatsapp.baileys_release", check_whatsapp_baileys_release),
    ("whatsapp.baileys_session", check_whatsapp_baileys_session),
    ("whatsapp.pairing_relay", check_whatsapp_pairing_relay),
    ("web.auth", check_web_auth),
    ("web.static", check_web_static),
    ("web.tls", check_web_tls),
    ("web.public_address", check_public_address),
    ("web.build_current", check_web_build_current),
    ("web.basemap", check_basemap),
    ("web.avatar_import", check_avatar_import),
    ("web.config_applier", check_config_applier),
    ("config.skill_overlays", check_skill_overlays),
    ("skills.plugins", check_skill_plugins),
    ("skills.plugin_imports", check_skill_plugin_imports),
    ("config.operator_persona", check_operator_persona),
    ("users.email_address_uniqueness", check_email_address_uniqueness),
    ("accounts.unmonitored", check_unmonitored_accounts),
    ("email.confirmation_answers", check_email_confirmation_answers),
    ("email.sender_match", check_email_sender_match),
    ("email.sender_flags", check_email_sender_flags),
    ("email.catch_all_trust", check_email_catch_all_trust),
    ("email.answer_unknown_senders_auth", check_email_answer_unknown_senders_auth),
    ("email.shared_address", check_email_shared_address),
    ("email.alias_config", check_email_alias_config),
    ("email.alias_recipient_header", check_email_alias_recipient_header),
    ("email.alias_volume", check_email_alias_volume),
    ("email.alias_feeds", check_email_alias_feeds),
    ("mail.connect_verified", check_mail_connect_verified),
    ("mail.account_isolation", check_mail_account_isolation),
    ("sandbox.masks", check_sandbox_masks),
)

# Checks that spawn a process and are therefore opt-in: a namespace
# (`sandbox.masks`) or a child importing plugin code (`skills.plugin_imports`).
# Kept as a set beside the registry rather than as a flag on the tuple: the
# registry is a mapping of name to function and stays readable as one.
DEEP_CHECKS = frozenset({"sandbox.masks", "skills.plugin_imports"})

LIVE_CHECKS = frozenset({"runtime.model_execution"})
"""Checks that reach a model, and therefore cost money.

Separate from ``DEEP_CHECKS``, which means "spawns a process". The two axes
look alike and are not: ``sandbox.masks`` is free and slow, this is billed and
slow, and no caller wants them selected by the same flag. ``web_app``'s deep
phase in particular runs every ``DEEP_CHECKS`` member under a budget sized for
one 30s check, and would bill a model call every time an admin opened the Health
pane. The vocabulary matches the ``live`` pytest marker, which draws the same
line for the same reason.
"""

# Each check's scope, so `scope=` can select *before* invoking. Filtering the
# results afterwards would mean `--scope image` in a volume-less `docker run`
# still opened the framework DB and stat'd a mount that isn't there — paying for
# the deployment-scoped checks in order to throw them away, in the one tier that
# exists because it is cheap. A check's results all carry its registry scope,
# and a unit test enforces that.
CHECK_SCOPES: dict[str, str] = {
    "push.credentials": DEPLOYMENT,
    "push.signing_key": DEPLOYMENT,
    "push.relay": DEPLOYMENT,
    "push.delivery": DEPLOYMENT,
    "runtime.platform": IMAGE,
    "runtime.bwrap": IMAGE,
    "runtime.model_cli": IMAGE,
    "runtime.gitleaks": IMAGE,
    "runtime.gws": IMAGE,
    # Deployment, not image: a credential is a property of an install, and the
    # per-user arm reads the install's own secrets table. A bare `docker run`
    # has neither and would report a missing key about nothing.
    "runtime.native_brain": DEPLOYMENT,
    "models.cli_auth": DEPLOYMENT,
    # Deployment: it reads the install's discovery caches and config file.
    "models.catalogue": DEPLOYMENT,
    "runtime.pdf_tools": IMAGE,
    # Image: which sqlite-vec build is installed, and whether it loads here.
    "memory.vector_search": IMAGE,
    "runtime.framework_db": DEPLOYMENT,
    # Deployment, not image: it queries the `tasks` table of an install's own
    # database, which a bare `docker run` has none of.
    "runtime.task_failure_rate": DEPLOYMENT,
    "runtime.writable_dirs": DEPLOYMENT,
    "runtime.mount_liveness": DEPLOYMENT,
    # Deployment: the rc is the VM's mount, bound into the daemon alone.
    "nextcloud.rclone_rc": DEPLOYMENT,
    "runtime.workspace_xattr": DEPLOYMENT,
    "runtime.workspace_mode": DEPLOYMENT,
    "runtime.egress_hold": DEPLOYMENT,
    "runtime.egress_rules": DEPLOYMENT,
    # Deployment: the tunnel is another container of the running stack.
    "runtime.vpn": DEPLOYMENT,
    "runtime.workspace_disk": DEPLOYMENT,
    "runtime.data_disk": DEPLOYMENT,
    "backups.off_volume": DEPLOYMENT,
    "backups.stack_files": DEPLOYMENT,
    # Deployment, not image: it walks a directory on the install's own disk and
    # reads the last sweep's row out of the framework database, neither of which
    # a bare `docker run` has.
    "runtime.session_log_dir": DEPLOYMENT,
    # Deployment, not image: every question it asks is about a rendered
    # config's paths and about a tree on the install's own disk. A bare
    # `docker run` has neither a users table nor a temp dir anything wrote to.
    "runtime.task_control_dir": DEPLOYMENT,
    # Deployment, not image: it needs a credential and network egress, neither of
    # which a bare `docker run` has. Not in DEEP_CHECKS — it spawns no namespace.
    "runtime.subscription_usage": DEPLOYMENT,
    # Deployment, not image: it needs a credential, a configured user and
    # network egress. In LIVE_CHECKS, so `--scope image` never reaches it
    # anyway — the scope is stated for the same reason every other one is.
    "runtime.model_execution": DEPLOYMENT,
    "security.skill_proxy": DEPLOYMENT,
    # Deployment, not image: "can this host create a namespace" is a property of
    # the deployment — the container's `security_opt`, the host's sysctl — where
    # `runtime.bwrap`'s "is the binary installed and runnable" is a property of
    # the image. The image tier runs `--scope image` in a bare `docker run` with
    # no `security_opt` and asserts no check fails, so an IMAGE scope here would
    # fail every correct image. See `check_sandbox_effective`.
    "security.sandbox_effective": DEPLOYMENT,
    # Deployment: whether a namespace can be made, as above.
    "security.cli_network": DEPLOYMENT,
    # Deployment: a delegated cgroup subtree is a property of how the install
    # runs the daemon (the container's root phase, or a unit's Delegate=).
    "security.task_cgroups": DEPLOYMENT,
    # Deployment: it asks `effective_sandboxing`, which is the run contract's.
    "security.linked_resource_binds": DEPLOYMENT,
    # Deployment, not image: it reaches `istota.executor` for the bwrap
    # capability probe, and the pairing it reports is a posture an operator
    # chose in a rendered config. The image tier asserts over `--scope image`
    # and must not go red for a deployment's own decision.
    "security.sandbox_credentials": DEPLOYMENT,
    "security.proxy_peer_check": DEPLOYMENT,
    "security.credential_broker": DEPLOYMENT,
    "security.skill_model_credential": DEPLOYMENT,
    # Deployment, not image: a master key is a property of an install, and the
    # thing it unlocks is that install's own secrets table. A bare `docker run`
    # has neither and would report a missing key about nothing.
    "security.secret_key": DEPLOYMENT,
    "security.admins": DEPLOYMENT,
    "security.key_separation": DEPLOYMENT,
    # Deployment: the stack's key files and the install's own database.
    "security.key_file_modes": DEPLOYMENT,
    "security.google_oauth_sealed": DEPLOYMENT,
    "security.credential_library": IMAGE,
    # Deployment, not image: every question it asks is about an install — which
    # users a rendered config declares, a file on that install's workspace, and
    # a row in its own secrets table. A bare `docker run` has none of the three.
    "security.credential_isolation": DEPLOYMENT,
    "security.wallet": DEPLOYMENT,
    # Reads the framework database: a count over this install's users.
    "security.egress_open_jobs": DEPLOYMENT,
    # Deployment: it reads the install's profiles and `i18n_strings`.
    "i18n.catalog": DEPLOYMENT,
    # The same: which languages are in use is in the profiles.
    "runtime.document_languages": DEPLOYMENT,
    # Deployment: a room policy and a sandbox are properties of an install.
    "security.room_scope_confinement": DEPLOYMENT,
    "browser.api_token": DEPLOYMENT,
    "browser.chrome_version": DEPLOYMENT,
    "browser.challenge_presses": DEPLOYMENT,
    "security.credential_backup": DEPLOYMENT,
    "security.signup_tags": DEPLOYMENT,
    "security.inline_credentials": DEPLOYMENT,
    "security.devbox_netfilter": DEPLOYMENT,
    "developer.forge_binaries": IMAGE,
    "developer.forge_config_drift": DEPLOYMENT,
    "developer.forge_wrapper_shadowing": IMAGE,
    "developer.forge_policy": DEPLOYMENT,
    "developer.forge_accounts": DEPLOYMENT,
    "developer.gitlab_reviewer": DEPLOYMENT,
    "developer.forge_transport": DEPLOYMENT,
    # Deployment, not image: four of its five results need a running
    # container to reach, and the fifth reads the rendered config file.
    # Deployment: it is a fact about what is filed on this host.
    "developer.repos_layout": DEPLOYMENT,
    "developer.container": DEPLOYMENT,
    # Deployment, not image: three of the four reach a network — a running
    # signaling server and a running Nextcloud — and the fourth reads counters
    # only the scheduler process has. A bare `docker run` can answer none of
    # them.
    "talk.signaling_reachable": DEPLOYMENT,
    "talk.signaling_chat_relay": DEPLOYMENT,
    "talk.signaling_auth": DEPLOYMENT,
    "talk.signaling_watchers": DEPLOYMENT,
    # Signs in to the configured Nextcloud: a server and an account.
    "nextcloud.connection": DEPLOYMENT,
    # Reaches the configured arr apps: an install's own stack.
    "servarr.connection": DEPLOYMENT,
    # Reads the framework database: a fact about this install's users.
    "sharing.ics_feeds": DEPLOYMENT,
    "sharing.ocm": DEPLOYMENT,
    "services.user_addresses": DEPLOYMENT,
    "sms.common": DEPLOYMENT,
    "sms.twilio": DEPLOYMENT,
    "sms.telnyx": DEPLOYMENT,
    "whatsapp.common": DEPLOYMENT,
    "whatsapp.billing": DEPLOYMENT,
    # Deployment, and not gated on the provider: both adapters stage an
    # inbound photo into a directory derived from `db_path`, which a bare
    # `docker run` has neither of.
    "whatsapp.media_staging": DEPLOYMENT,
    # Deployment: whether the GIF decoder is installed is a fact about the
    # host's extras, and a bare image has no WhatsApp configured to need it.
    "whatsapp.gif_decoder": DEPLOYMENT,
    # Deployment: a setting, and a file the daemon downloads once it runs.
    "runtime.speech_model": DEPLOYMENT,
    # Deployment: one reads in-process counters that only the daemon has,
    # the other a paired credential on disk. A bare `docker run` has
    # neither.
    "whatsapp.baileys_bridge": DEPLOYMENT,
    "whatsapp.baileys_release": DEPLOYMENT,
    "whatsapp.baileys_session": DEPLOYMENT,
    "whatsapp.pairing_relay": DEPLOYMENT,
    "web.auth": DEPLOYMENT,
    "web.static": IMAGE,
    # Deployment: a handshake with the running stack's nginx.
    "web.tls": DEPLOYMENT,
    # Deployment: it fetches the install's own public address.
    "web.public_address": DEPLOYMENT,
    # Deployment, not image: it compares the bundle against the checkout it
    # was built from, and a bare `docker run` has no checkout.
    "web.build_current": DEPLOYMENT,
    # Deployment, not image: it reads the rendered config and reaches the
    # network. A bare `docker run` can answer neither.
    "web.basemap": DEPLOYMENT,
    # Deployment: every fact it reports is in the framework database or the
    # rendered config — the counts in `user_avatars` and what the last import
    # tick wrote down. A bare `docker run` has neither.
    "web.avatar_import": DEPLOYMENT,
    # Deployment: it reads the config request table in the framework database.
    "web.config_applier": DEPLOYMENT,
    # Deployment: it walks the workspace mount, which a bare `docker run` has
    # none of.
    "config.skill_overlays": DEPLOYMENT,
    # Deployment: plugins are what an install put beside the image, and the
    # wheel directory is the stack's bind.
    "skills.plugins": DEPLOYMENT,
    "skills.plugin_imports": DEPLOYMENT,
    # Deployment: it reads the file root and the configured users' folders,
    # which a bare `docker run` has none of.
    "config.operator_persona": DEPLOYMENT,
    # Deployment: it reads the install's own import record.
    "runtime.bare_metal_import": DEPLOYMENT,
    # Deployment: it reads the install's own user tables.
    "users.email_address_uniqueness": DEPLOYMENT,
    "accounts.unmonitored": DEPLOYMENT,
    "email.confirmation_answers": DEPLOYMENT,
    "email.sender_match": DEPLOYMENT,
    "email.sender_flags": DEPLOYMENT,
    "email.catch_all_trust": DEPLOYMENT,
    "email.answer_unknown_senders_auth": DEPLOYMENT,
    "email.shared_address": DEPLOYMENT,
    "email.alias_config": DEPLOYMENT,
    "email.alias_recipient_header": DEPLOYMENT,
    "email.alias_volume": DEPLOYMENT,
    "email.alias_feeds": DEPLOYMENT,
    # Image: it builds the TLS context and reads nothing a deployment provides.
    "mail.connect_verified": IMAGE,
    "mail.account_isolation": DEPLOYMENT,
    "sandbox.masks": DEPLOYMENT,
}


CONFIG_GATE = "config.loaded"
"""Name of the gate result below.

Deliberately in neither ``CHECKS`` nor ``CHECK_SCOPES``, and a test says so.
Every check in the registry answers a question about the host; this one answers
whether the run is about *this* host at all, and a run it says no to renders
nothing else — so it has no ``only=`` prefix to be selected by and nothing to
filter. Its ``scope`` is set explicitly on every result all the same, since a
machine consumer reads the same field off it as off any other row.
"""

#: Cap for a config path quoted into a ``detail``. Wider than
#: :func:`_probe_output_line`'s default because the whole value is the finding
#: here rather than an excerpt of somebody's stderr, and a truncation is marked
#: — an operator told that a path did not resolve must not be shown a different
#: path from the one that was tried.
_NAMED_PATH_CHARS = 200


def _named_path(raw: str) -> str:
    """One capped line for a config path, with a visible cut when it is capped."""
    flat = " ".join(raw.split())
    if len(flat) <= _NAMED_PATH_CHARS:
        return flat
    return flat[:_NAMED_PATH_CHARS] + "\u2026"


def _is_task_process() -> bool:
    """Was this process's environment built for a task.

    That includes a cron ``command`` job and a heartbeat ``shell-command``: they
    run in the task sandbox, with ``config/`` unbound (ISSUE-886).
    """
    return bool(_non_daemon_env_markers())


def config_visibility(
    config: "Config", requested: Path | None = None, scope: str = ""
) -> CheckResult | None:
    """``None`` when this run can see the deployment's config; a result when it cannot.

    ``load_config`` returns a bare ``Config()`` when no candidate resolves, and
    says so nowhere. Every path-and-policy check then answers about defaults — a
    relative ``data/istota.db``, the default temp dir, a whole ``[security]``
    block the operator never wrote — while reading exactly like a run about the
    real deployment. Two findings from the run that produced ISSUE-412 are
    explained by that and by nothing else: ``FAIL runtime.task_failure_rate —
    data/istota.db: no such table: tasks`` and ``OK runtime.framework_db —
    data/istota.db: quick_check clean``, both about a stray zero-byte file an
    earlier probe left in the task's own workspace.

    **Inside a task this is unconditional.** ``build_clean_env`` exports
    ``ISTOTA_CONFIG_PATH`` naming a file under ``config/``, and ``config/`` is
    bound into no sandbox on purpose — it holds emissaries, persona and
    guidelines, which are prompt text. So the exported path never resolves in
    there and a sandboxed doctor run can never be about the real deployment.

    **The verdict splits on the same principle as ``_deployment_sandboxing``
    and not on the same predicate.** A boundary doing its job is not a fault —
    reporting the unreadable config as one is the ISSUE-381 shape 492a91e9
    existed to remove — so a *task* gets a ``SKIP``. But the question here is
    "is this process the daemon", not "would a bwrap probe from here be
    nested", and ``ISTOTA_SANDBOXED`` answers only the second: `task_env` sets
    it under ``skill_proxy_enabled and effective_sandboxing``, while
    ``ISTOTA_CONFIG_PATH`` is set on ``config_path is not None`` alone. So on a
    ``sandbox_enabled`` deployment with the proxy off — warned about at config
    load since ISSUE-393, and shipped — the marker is absent while the config
    directory is just as unreachable, and keying on it would ``FAIL`` a task
    with a remedy it cannot follow. ``_is_task_process`` is the right width.

    A task on an *unconfined* deployment reaches none of this: its exported path
    resolves and the gate opens. So the only cost of the wider predicate is that
    a genuinely broken install seen from inside a task reads as a ``SKIP``, and
    492a91e9 accepted exactly that trade for exactly this reason — every
    authoritative surface (the boot log, the interval sweep, the admin Health
    pane, the heartbeat) runs in the daemon, where no marker exists.

    Anything else that named a path it could not read is a ``FAIL``: a broken
    install, wrong permissions, a stale exported value, and a state nothing
    reported before. Naming nothing and finding nothing is a ``FAIL`` too, with
    its own reason and remedy — the exit code has to stay 1 there, because that
    invocation used to run 31 checks against defaults and exit 1 on the several
    that fail, and ``verdict``'s own docstring already draws this line for the
    empty list: a run that checked nothing must not read as a run that passed
    everything. Only the task arm exits 0, where a non-zero code every time a
    task runs doctor is noise about a boundary behaving correctly.

    **``--scope image`` is exempt**, and that is the one narrowing flag that is
    not just choosing which fiction to print. ``IMAGE`` is defined a few lines
    below ``OK, WARN, FAIL, SKIP`` as what "can be answered by a bare ``docker
    run`` with no volumes", which is precisely a host with no config on any
    search path; swallowing that scope would make a loaded config a precondition
    for the one scope declared not to need one. ``--only`` is *not* exempt: it
    selects by name across both scopes and carries no such declaration.

    **The caller renders this instead of the registry, rather than beside it.**
    Pushing three-state discipline down into every config-reading check would be
    faithful and would touch most of the 31; it would also leave a reader taking
    ``OK runtime.framework_db`` as a statement about the deployment, since one
    honest line among 31 fictional ones does not stop that. There is no subset
    of a config-less deployment-scoped run worth reading.

    The task arm's whole point has to live in ``detail``: ``render_text`` prints
    a remedy only for ``WARN`` and ``FAIL``, so a ``SKIP``'s is seen by
    ``--json`` and the admin pane and not by the operator or the model reading
    the terminal.

    Keyed on ``config.config_path``, which ``load_config`` sets to the file it
    actually opened, rather than on the environment: the environment says what
    was *asked for*, and a deployment can resolve a config without either
    variable being set. ``executor`` and ``scheduler`` already ask the same
    question the same way. Never raises — it runs on the CLI's own entry path,
    where a traceback replaces the diagnostic it was asked for.
    """
    if config.config_path is not None:
        return None
    if scope == IMAGE:
        return None

    # Branch on `source`, never on `named`: the rendered form of a whitespace
    # path collapses to empty, and reading that as "nothing was named" reports
    # the wrong cause with the wrong remedy for `-c "   "`.
    exported = os.environ.get("ISTOTA_CONFIG_PATH") or ""
    if requested is not None:
        source, named = "-c", _named_path(str(requested))
    elif exported:
        source, named = "ISTOTA_CONFIG_PATH", _named_path(exported)
    else:
        source, named = "", ""

    if _is_task_process():
        where = f" ({source} names {named}, which does not resolve here)" if source else ""
        return CheckResult(
            CONFIG_GATE,
            SKIP,
            (
                f"no config file was loaded{where}, and this process is a task "
                "rather than the daemon; the config directory is bound into no "
                "sandbox by design, so every check would answer about a default "
                "Config rather than about this deployment. Nothing else was run."
            ),
            remedy="Run `istota doctor` on the host as the daemon user.",
            scope=DEPLOYMENT,
        )

    if source:
        return CheckResult(
            CONFIG_GATE,
            FAIL,
            (
                f"{source} names {named or '(an empty path)'}, which does not "
                "resolve, so no config file was loaded and every check would "
                "answer about a default Config rather than about this "
                "deployment. Nothing else was run."
            ),
            remedy=(
                "Point it at the deployment's config.toml, or run this as a user "
                "that can read it."
            ),
            scope=DEPLOYMENT,
        )

    return CheckResult(
        CONFIG_GATE,
        FAIL,
        (
            "no config file was found in any of the standard locations, so every "
            "check would answer about a default Config rather than about a "
            "deployment. Nothing else was run."
        ),
        remedy=(
            "Pass `-c PATH`, or run this where one of `config/config.toml`, "
            "`~/.config/istota/config.toml` or `/etc/istota/config.toml` resolves."
        ),
        scope=DEPLOYMENT,
    )


def run_checks(
    config: "Config",
    *,
    only: tuple[str, ...] = (),
    skip: tuple[str, ...] = (),
    scope: str = "",
    deep: bool = False,
    live: bool = False,
    probe: bool = True,
) -> list[CheckResult]:
    """Run the registry, in order, and return every result.

    ``only`` selects by registry-name prefix (all checks when empty); ``skip``
    excludes by the same kind of prefix and wins over ``only``, for a caller
    that wants nearly everything. ``scope`` narrows to ``IMAGE`` or
    ``DEPLOYMENT``. ``deep`` opts into the checks that spawn a process, and
    ``live`` into the ones that reach a model and bill for it — two axes, not
    one, because no caller wants both from the same flag.
    ``probe=False`` forbids spawning anything: a check that would exec something
    answers from the filesystem alone and says so in its ``detail``.

    Every selector filters *before* invoking, so a narrowed run does not pay for
    the checks it discards.

    A check that raises is reported as ``FAIL`` with the exception text. Doctor
    never raises, because it runs on the daemon's start-up path — an exception
    there would turn a diagnostic into an outage.
    """
    results: list[CheckResult] = []
    for name, func in CHECKS:
        if name in DEEP_CHECKS and not deep:
            continue
        # Before invoking, like every other selector — a live check discarded
        # after the fact is a live check that already billed.
        if name in LIVE_CHECKS and not live:
            continue
        if only and not any(name.startswith(prefix) for prefix in only):
            continue
        if skip and any(name.startswith(prefix) for prefix in skip):
            continue
        if scope and CHECK_SCOPES.get(name) != scope:
            continue
        try:
            produced = func(config, probe)
        except Exception as exc:  # noqa: BLE001 - deliberate: see the docstring
            logger.debug("doctor check %s raised", name, exc_info=True)
            results.append(
                CheckResult(
                    name,
                    FAIL,
                    f"the check itself raised {type(exc).__name__}: {exc}",
                    remedy="This is a defect in the check, not necessarily in the deployment.",
                    scope=CHECK_SCOPES.get(name, DEPLOYMENT),
                )
            )
            continue
        produced_list = [produced] if isinstance(produced, CheckResult) else list(produced)
        results.extend(produced_list)
    return results


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def config_secrets(config: "Config") -> list[str]:
    """Every configured credential value, for the renderers' redaction pass.

    Reuses ``admin_config_view``'s field-level classification so there is one
    answer to "is this field a credential", rather than a second list here that
    drifts from the one the config page uses.
    """
    from istota.webui.admin_config_view import is_secret_field

    found: list[str] = []

    def _consider(value, key: str, field_name: str, depth: int) -> None:
        """Classify one value, recursing through the containers config uses.

        Dicts and lists are traversed, not skipped: ``config.users`` is a
        ``dict[str, UserConfig]`` and every per-user credential lives under it,
        so a walk that only followed dataclass attributes would leave the
        largest group of secrets out of the redaction pass while claiming to
        reuse ``admin_config_view``'s classification.
        """
        if depth > 6:
            return
        if hasattr(value, "__dataclass_fields__"):
            _walk(value, f"{key}.", depth + 1)
            return
        if isinstance(value, dict):
            # A dict the classifier flags wholesale — `brain.native.extra_headers`
            # is the live case — has credential *contents* whatever its keys are
            # called. Harvest every string in it rather than re-asking about each
            # header name, or a spelling nobody anticipated is the one that
            # escapes redaction.
            if is_secret_field(key, field_name):
                for sub_value in value.values():
                    if isinstance(sub_value, str) and len(sub_value) >= _MIN_SECRET_LEN:
                        found.append(sub_value)
                return
            for sub_key, sub_value in value.items():
                # Otherwise a dict key is a name (a user id, a header name), so
                # classification travels with it as a field name would.
                _consider(sub_value, f"{key}.{sub_key}", str(sub_key), depth + 1)
            return
        if isinstance(value, (list, tuple)):
            for item in value:
                _consider(item, key, field_name, depth + 1)
            return
        if isinstance(value, str) and len(value) >= _MIN_SECRET_LEN:
            if is_secret_field(key, field_name):
                found.append(value)

    def _walk(obj, prefix: str, depth: int) -> None:
        if depth > 6:
            return
        for field_name in getattr(obj, "__dataclass_fields__", {}):
            value = getattr(obj, field_name, None)
            _consider(value, f"{prefix}{field_name}", field_name, depth)

    _walk(config, "", 0)
    return found


def _redact(text: str, secrets: Iterable[str] | None) -> str:
    """Replace every configured credential value in `text`.

    Check authors are forbidden from putting a credential in ``detail`` or
    ``remedy``. This does not take their word for it: ``detail`` carries
    observed paths and raw exception text, and both cross an HTTP boundary to
    the admin dashboard.
    """
    if not secrets:
        return text
    for secret in secrets:
        if secret and len(secret) >= _MIN_SECRET_LEN and secret in text:
            text = text.replace(secret, _REDACTED)
    return text


def _redacted_results(
    results: list[CheckResult], secrets: Iterable[str] | None
) -> list[CheckResult]:
    if not secrets:
        return results
    secret_list = [s for s in secrets if s and len(s) >= _MIN_SECRET_LEN]
    if not secret_list:
        return results
    return [
        replace(
            r,
            detail=_redact(r.detail, secret_list),
            remedy=_redact(r.remedy, secret_list),
        )
        for r in results
    ]


def redact(results: list[CheckResult], config: "Config") -> list[CheckResult]:
    """Results with every configured credential value replaced.

    For the consumers that are not the renderers — the start-up log lines and
    the operator alert. Those cross boundaries too (a log file, a Talk room),
    and several checks interpolate raw exception text into ``detail``.
    """
    return _redacted_results(results, config_secrets(config))


def render_json(results: list[CheckResult], *, secrets: Iterable[str]) -> str:
    """A stable array of objects, for the image tests and the admin endpoint.

    Always valid JSON, including when checks failed — a machine consumer that
    has to distinguish "the run found problems" from "the run produced garbage"
    has already lost.

    ``secrets`` is required rather than defaulting to none, because this output
    crosses an HTTP boundary to the admin dashboard and a caller that simply
    forgot the argument would be fail-open. Pass ``config_secrets(config)``, or
    ``()`` to say deliberately that there is nothing to redact.
    """
    return json.dumps(check_payload(_redacted_results(results, secrets)), indent=2)


def check_payload(results: list[CheckResult]) -> list[dict]:
    """The wire shape of a result list — the one definition of it.

    Both the CLI's ``--json`` and the admin endpoint go through here, so a key
    added for the image test tier cannot reach one and miss the other. That
    divergence is invisible to tests that assert each surface against its own
    hardcoded dict, which is what they were doing.

    Does **not** redact: callers pass results that already have been. Redaction
    is not optional and so does not belong in a shape function, where an
    argument could be forgotten.
    """
    return [
        {
            "name": r.name,
            "status": r.status,
            "detail": r.detail,
            "remedy": r.remedy,
            "scope": r.scope,
            "code": r.code,
        }
        for r in results
    ]


# The daemon's own runs, kept for the Health pane. On the Docker stack the web
# process is another container without the daemon's sandbox profile, cgroup or
# devbox sockets, so a run there answered for the wrong container. A reserved
# shared_kv namespace: written by the daemon and the admin route, never by a task.
REPORT_NAMESPACE = "_doctor"
_REPORT_KEY = "report"
_DEEP_REPORT_KEY = "deep_report"
_REQUEST_KEY = "request"
_SANDBOX_KEY = "sandbox"
_ANSWERED_KEY = "answered"
_LOOP_KEY = "loop"
# How often the main loop says it is alive.
LOOP_ALIVE_INTERVAL_SECONDS = 30
# The request poll runs on the scheduler's dispatch loop every tick, so a held
# write lock skips the tick rather than stalling it.
_REQUEST_POLL_BUSY_MS = 2000


def _report_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def record_report(
    config: "Config", results: list[CheckResult], *, deep: bool = False,
    request_id: str | None = None,
) -> None:
    """Keep a run's results, already redacted, for the Health pane. Never raises."""
    if not Path(config.db_path).exists():
        return
    from istota import db

    report = {"at": _report_now(), "request_id": request_id, "checks": check_payload(results)}
    if not deep:
        # Only the daemon mounts the model-listing key file, so Admin >
        # Configuration shows this answer rather than its own (#859).
        from .config import anthropic_listing_key_path

        report["listing_key_present"] = _listing_key_state(anthropic_listing_key_path(config))[0]
    value = json.dumps(report)
    try:
        with db.get_db(config.db_path) as conn:
            db.shared_kv_set(conn, REPORT_NAMESPACE,
                             _DEEP_REPORT_KEY if deep else _REPORT_KEY, value, "daemon")
    except Exception as exc:  # noqa: BLE001 - a record of the run, not the run
        logger.warning("doctor_report_unwritten err=%s", exc)


def record_sandbox_verdict(config: "Config", effective: bool) -> None:
    """Publish whether this daemon's tasks run sandboxed. Never raises."""
    if not Path(config.db_path).exists():
        return
    from istota import db

    value = json.dumps({"effective": bool(effective), "at": _report_now()})
    try:
        with db.get_db(config.db_path) as conn:
            db.shared_kv_set(conn, REPORT_NAMESPACE, _SANDBOX_KEY, value, "daemon")
    except Exception as exc:  # noqa: BLE001 - a record, not the probe
        logger.warning("doctor_sandbox_verdict_unwritten err=%s", exc)


def daemon_sandbox_verdict(config: "Config") -> bool | None:
    """What the daemon found at boot about its tasks' sandbox, or None.

    For a gate in another process, the web container above all, whose own
    bwrap probe answers for a container that runs no task.
    """
    if not Path(config.db_path).exists():
        return None
    from istota import db

    try:
        with db.get_db(config.db_path) as conn:
            row = db.shared_kv_get(conn, REPORT_NAMESPACE, _SANDBOX_KEY)
    except Exception as exc:  # noqa: BLE001 - the caller falls back to its own probe
        logger.warning("doctor_sandbox_verdict_unread err=%s", exc)
        return None
    if row is None:
        return None
    return bool(json.loads(row["value"]).get("effective"))


def record_loop_alive(config: "Config") -> None:
    """Stamp a pass of the daemon's main loop, for the admin page. Never raises.

    Called on the loop thread, so a stalled loop stops stamping, and a held
    write lock costs one stamp rather than a stall.
    """
    if not Path(config.db_path).exists():
        return
    from istota import db

    value = json.dumps({"at": _report_now()})
    try:
        with db.get_db(config.db_path, busy_timeout_ms=_REQUEST_POLL_BUSY_MS) as conn:
            db.shared_kv_set(conn, REPORT_NAMESPACE, _LOOP_KEY, value, "daemon")
    except Exception as exc:  # noqa: BLE001 - a record, not the loop
        logger.warning("doctor_loop_alive_unwritten err=%s", exc)


def loop_health(
    conn: "sqlite3.Connection", config: "Config", now: datetime,
) -> tuple[str | None, bool]:
    """When the daemon's main loop last said it was alive, and whether that is recent.

    A pass may take up to the stall watchdog's threshold before it counts as a
    stall, so the bound is that plus two stamps, one of them lost to a lock.
    """
    from istota import db

    from .config import SchedulerConfig

    row = db.shared_kv_get(conn, REPORT_NAMESPACE, _LOOP_KEY)
    if row is None:
        return None, False
    at = json.loads(row["value"])["at"]
    # 0 turns the watchdog off, not the badge.
    stall = config.scheduler.loop_stall_alert_seconds
    if stall <= 0:
        stall = SchedulerConfig().loop_stall_alert_seconds
    limit = timedelta(seconds=stall + 2 * LOOP_ALIVE_INTERVAL_SECONDS)
    return at, now - datetime.fromisoformat(at) < limit


def daemon_listing_key_present(config: "Config") -> bool | None:
    """Whether the daemon's last run found a model-listing key, or None when
    no run has said. Never raises."""
    try:
        report = read_reports(config)["report"]
    except Exception as exc:  # noqa: BLE001 - the caller shows "unknown"
        logger.warning("doctor_listing_key_unread err=%s", exc)
        return None
    if not report or not isinstance(report.get("listing_key_present"), bool):
        return None
    return report["listing_key_present"]


def read_reports(config: "Config") -> dict:
    """The last shallow and deep runs, any pending request, and the last
    request answered, each or None."""
    out: dict = {"report": None, "deep_report": None, "request": None, "answered": None}
    if not Path(config.db_path).exists():
        return out
    from istota import db

    with db.get_db(config.db_path) as conn:
        for name, key in (("report", _REPORT_KEY), ("deep_report", _DEEP_REPORT_KEY),
                          ("request", _REQUEST_KEY), ("answered", _ANSWERED_KEY)):
            row = db.shared_kv_get(conn, REPORT_NAMESPACE, key)
            if row is not None:
                out[name] = json.loads(row["value"])
    return out


def request_run(config: "Config", *, deep: bool) -> dict:
    """Ask the daemon for a run on its next tick, joining a request still pending.

    Joined rather than queued: two admins pressing the button want one answer.
    A pending deep request stays deep.
    """
    from istota import db

    with db.get_db(config.db_path) as conn:
        # One write transaction from the read: the daemon taking the request
        # between them would lose a deep upgrade, or answer it twice.
        conn.execute("BEGIN IMMEDIATE")
        row = db.shared_kv_get(conn, REPORT_NAMESPACE, _REQUEST_KEY)
        if row is not None:
            request = json.loads(row["value"])
            request["deep"] = bool(request.get("deep")) or deep
        else:
            request = {"id": uuid.uuid4().hex[:12], "deep": deep, "at": _report_now()}
        db.shared_kv_set(conn, REPORT_NAMESPACE, _REQUEST_KEY, json.dumps(request), "web")
    return request


def request_pending(config: "Config") -> bool:
    """Whether a run is waiting. One indexed read, for the dispatch loop."""
    if not Path(config.db_path).exists():
        return False
    from istota import db

    with db.get_db(config.db_path, busy_timeout_ms=_REQUEST_POLL_BUSY_MS) as conn:
        return db.shared_kv_get(conn, REPORT_NAMESPACE, _REQUEST_KEY) is not None


def record_answered(config: "Config", request: dict) -> None:
    """Mark a request answered, whatever its runs found. Never raises.

    What the pane waits on: a report's own ``request_id`` is overwritten by the
    next sweep, so it is not a reliable sign the request was answered.
    """
    if not Path(config.db_path).exists():
        return
    from istota import db

    value = json.dumps({"id": request["id"], "deep": bool(request.get("deep")),
                        "at": _report_now()})
    try:
        with db.get_db(config.db_path) as conn:
            db.shared_kv_set(conn, REPORT_NAMESPACE, _ANSWERED_KEY, value, "daemon")
    except Exception as exc:  # noqa: BLE001 - a record of the run, not the run
        logger.warning("doctor_answered_unwritten err=%s", exc)


def take_request(config: "Config") -> dict | None:
    """The pending request, removed in the same transaction, or None."""
    if not Path(config.db_path).exists():
        return None
    from istota import db

    with db.get_db(config.db_path) as conn:
        row = conn.execute(
            "DELETE FROM shared_kv WHERE namespace = ? AND key = ? RETURNING value",
            (REPORT_NAMESPACE, _REQUEST_KEY),
        ).fetchone()
    return json.loads(row["value"]) if row is not None else None


_STATUS_ORDER = {FAIL: 0, WARN: 1, OK: 2, SKIP: 3}


def render_text(results: list[CheckResult], *, secrets: Iterable[str]) -> str:
    """One line per check, grouped by prefix, with remedies indented beneath.

    Grouping is by the first dotted segment, in the order the registry produced
    them, so the output reads the same way twice running.

    ``secrets`` is required for the same reason as in :func:`render_json`:
    terminal output is where a pasted credential ends up in a bug report.
    """
    lines: list[str] = []
    current_group = ""
    for r in _redacted_results(results, secrets):
        group = r.name.split(".", 1)[0]
        if group != current_group:
            if lines:
                lines.append("")
            lines.append(f"{group}:")
            current_group = group
        lines.append(f"  {r.status.upper():<5} {r.name}  {r.detail}")
        if r.status in (WARN, FAIL) and r.remedy:
            lines.append(f"        -> {r.remedy}")
    return "\n".join(lines)


def exit_code(results: list[CheckResult]) -> int:
    """1 if any check failed, else 0. Warnings are not failures."""
    return 1 if any(r.status == FAIL for r in results) else 0


def summarize(results: list[CheckResult]) -> dict[str, int]:
    """Count by status — for a log line, and for the interval check's transition."""
    counts = {OK: 0, WARN: 0, FAIL: 0, SKIP: 0}
    for r in results:
        counts[r.status] = counts.get(r.status, 0) + 1
    return counts


def verdict(results: list[CheckResult]) -> tuple[bool, str]:
    """``(healthy, one-line summary)`` — for a caller that reports pass/fail.

    ``healthy`` is False when any result is ``FAIL``, matching :func:`exit_code`
    exactly, so a caller reading the bool and a caller reading the int never
    disagree about the same deployment. A ``WARN`` is named in the summary and
    does not make the verdict unhealthy: a warning that pages someone is a
    failure wearing the wrong label. That is a deliberate change from
    ``heartbeat._check_self``, which appended its high-failure-rate finding to
    the same list as its real failures and so paged for it.

    Built on :func:`summarize`'s counts rather than re-walking the list, which
    is also what keeps the two in step.

    Named ``verdict`` rather than ``summarize`` because that name is taken and
    returns a different type, and rather than ``health`` because ``healthy`` is
    already the field it produces. On an empty list it says "no checks ran"
    rather than rendering four zeroes: a run that checked nothing must not read
    as a run that passed everything.
    """
    if not results:
        return True, "no checks ran"
    counts = summarize(results)
    summary = ", ".join(f"{counts.get(status, 0)} {status}" for status in (OK, WARN, FAIL, SKIP))
    return counts.get(FAIL, 0) == 0, summary


def failing(results: list[CheckResult]) -> list[CheckResult]:
    """Just the failures, sorted by name — what an alert names.

    By name rather than by severity: everything here is already ``FAIL``, so
    there is no severity left to order by, and a stable alphabetical order makes
    two alerts about the same set of problems read identically.
    """
    return sorted((r for r in results if r.status == FAIL), key=lambda r: r.name)
