"""CLI interface for local testing and administration."""

import argparse
import errno
import importlib.metadata
import json
import logging
import math
import os
import smtplib
import sqlite3
import sys
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from typing import NoReturn

from . import db
from . import permissions
from . import user_profiles
from .build_info import version_label
from istota.sandbox.user_scope import is_scopable_user_id
from .config import load_config
from .lib.sqlite_util import connect_read_only, is_locked_error
from .mail.ownership import user_id_refusal
from .logging_setup import setup_logging
from .storage import (
    ensure_user_directories_v2,
    user_directories_exist_v2,
    init_user_memory_v2,
    get_memory_line_count_v2,
    get_user_base_path,
)
from istota.usage.window import unmeasured_window, usage_window
from istota.usage.render import (
    COST_PLACEHOLDER,
    fmt_context,
    fmt_int,
    render_cost,
)


def _installed_version() -> str:
    """The installed distribution's version with its commit, or a placeholder.

    The commit is appended unless the checkout is exactly on that release's
    tag, through the same `build_info.version_label` `/admin` reads (ISSUE-569).

    `importlib.metadata.version` raises `PackageNotFoundError` when istota is
    importable but not installed — the Linux tier's image, which reaches the
    source through a path entry in its venv and so has no distribution metadata
    for the package (ISSUE-398). That raise happened while *building the
    parser*, so it took down every command rather than only `--version`.
    """
    try:
        version = importlib.metadata.version("istota")
    except importlib.metadata.PackageNotFoundError:
        return "unknown (not installed)"
    return version_label(version=version)


#: `istota init` refusing a database a newer release migrated. Distinct from 1,
#: so `istota-stack rollback` can tell "this image cannot run that database"
#: from any other failure.
EXIT_SCHEMA_TOO_NEW = 3


def _refuse_newer_schema(refusal) -> int:
    print(
        f"[istota] REFUSE: {refusal}. Run that release again, or restore a database "
        "backup taken before it migrated.",
        file=sys.stderr,
    )
    return EXIT_SCHEMA_TOO_NEW


def cmd_init(args):
    """Initialize the database."""
    path = Path(args.config) if args.config else None
    # Schema preparation must precede DB overlays and legacy-default capture.
    config = load_config(path, apply_db_overlays=False)
    if getattr(args, "check_schema", False):
        refusal = db.check_schema_version(config.db_path)
        return _refuse_newer_schema(refusal) if refusal is not None else 0
    config.db_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        db.init_db(config.db_path)
    except db.SchemaTooNew as refusal:
        return _refuse_newer_schema(refusal)
    config = load_config(path)
    print(f"Database initialized at {config.db_path}")
    _init_sync_operator_persona(config)
    _init_retire_user_personas(config)
    _init_move_native_keys(config)
    if getattr(args, "relocate_rooms", False):
        from istota.maintenance.room_relocate import migrate_database, reconcile_mount, record_outcome
        if getattr(args, "scheduler_stopped", False):
            # The pool's shutdown leaves an in-flight task `running`; with the
            # scheduler stopped it is an orphan, not a live task (ISSUE-690).
            from istota.scheduler import recover_orphaned_tasks_on_startup
            released = recover_orphaned_tasks_on_startup(config)
            if released:
                print(f"Recovered {released} task(s) the stopped scheduler left in flight")
        problems: list[str] = []
        result = migrate_database(config.db_path, problems=problems)
        if result == 0:
            # A fresh install has no mappings and may not have seeded its user
            # workspaces yet. There is nothing for the reconciliation to rewrite.
            with db.get_db(config.db_path) as conn:
                pending = conn.execute("SELECT 1 FROM room_token_migration LIMIT 1").fetchone()
            if pending:
                result = reconcile_mount(config, problems=problems)
        record_outcome(config, result, problems)
        return result


# Outcomes an operator needs to hear about at deploy; the rest are routine.
_PERSONA_SYNC_REPORTED = frozenset({"root_unavailable", "refused", "wrote_shipped_beside"})


def _init_sync_operator_persona(config) -> None:
    """Run the operator persona sync from ``init``; never changes its exit code.

    ``init`` runs at every deploy and start on every shape, before the
    scheduler, so a new shipped persona lands here first. The scheduler's
    ``operator-persona`` gate retries what a down mount skipped.
    """
    try:
        from istota.prompts.persona import sync_operator_persona

        result = sync_operator_persona(config)
    except Exception as exc:  # noqa: BLE001 - a deploy must not fail on this
        print(f"operator persona: sync failed ({type(exc).__name__})", file=sys.stderr)
        return
    if result.action in _PERSONA_SYNC_REPORTED:
        detail = f": {result.detail}" if result.detail else ""
        print(f"operator persona: {result.action}{detail}", file=sys.stderr)


def _init_move_native_keys(config) -> None:
    """Move users' `native_brain/api_key` secrets to `provider_keys/<native's
    provider>`, once; never changes the exit code.

    With no native provider configured the rows are left where they are, since
    there is no provider to file them under; they move at the first `init`
    after one is set.
    """
    provider_id = (config.brain.native.provider or "").strip()
    if not provider_id or provider_id not in config.providers:
        return
    try:
        from istota.credentials import store as secrets_store

        moved = secrets_store.move_legacy_native_keys(config.db_path, provider_id)
    except Exception as exc:  # noqa: BLE001 - a deploy must not fail on this
        print(f"provider keys: moving native_brain keys failed ({type(exc).__name__})", file=sys.stderr)
        return
    if moved:
        print(f"provider keys: moved {moved} native_brain/api_key secret(s) to provider_keys/{provider_id}")


def _init_retire_user_personas(config) -> None:
    """Retire per-user PERSONA.md copies from ``init``; never changes its exit code.

    After the sync, so a copy equal to the operator file just written is
    recognised as unedited. Notices are written, never delivered, since
    ``init`` runs with every service stopped.
    """
    try:
        from istota.maintenance import persona_retire

        outcomes = persona_retire.retire_user_personas(config)
    except Exception as exc:  # noqa: BLE001 - a deploy must not fail on this
        print(f"user personas: retirement failed ({type(exc).__name__})", file=sys.stderr)
        return
    for outcome in outcomes:
        if outcome.action == persona_retire.ACTION_REFUSED or outcome.notice_failed:
            detail = f": {outcome.detail}" if outcome.detail else ""
            print(f"user persona {outcome.user_id}: {outcome.action}{detail}", file=sys.stderr)


def cmd_local_models(args) -> int:
    """The model files Istota runs itself; see `maintenance/model_cache.py`."""
    from istota.lib import local_models
    from istota.maintenance import model_cache

    def refuse(reason) -> int:
        print(f"istota local-models {args.local_models_action}: {reason}", file=sys.stderr)
        return 1

    name = getattr(args, "name", None)
    config = load_config(Path(args.config) if args.config else None)
    try:
        usage = model_cache.usage(config)
        known = model_cache.known_models()
        if name is not None and name not in known and name != usage.unresolved:
            return refuse(f"no model is called {name!r}. The names are: {', '.join(sorted(known))}")
        if args.local_models_action == "list":
            return _print_local_models(model_cache.list_models(usage), args.json)
        if args.local_models_action == "download":
            model = known.get(name) or local_models.resolve(local_models.parse_speech_model(name))
            files = local_models.fetch_model(model)
            print(f"{name} is installed and its checksum is right ({_megabytes(model.size)})")
            for path in files.values():
                print(f"  {path}")
            return 0
        if args.local_models_action == "remove":
            if name not in known:
                print(f"{name} is not installed, so there is nothing to remove")
                return 0
            result = model_cache.remove_model(name, usage, force=args.force)
            if not result["removed"]:
                print(f"{name} is not installed, so there is nothing to remove")
                return 0
            print(f"removed {name}, {_megabytes(result['freed'])}. {result['takeover']}".rstrip())
            return 0
        return _print_pruned(model_cache.prune(usage, apply=args.yes), args)
    except model_cache.InUseError as e:
        return refuse(f"{e} Pass --force to remove it anyway")
    except ImportError as e:
        return refuse(f"a package is missing ({e}). Install the `whisper` or `memory-search` extra")
    except Exception as e:
        # The Hub client raises many kinds, and each says what went wrong.
        return refuse(str(e) or type(e).__name__)


def _megabytes(size: int) -> str:
    return f"{size / 1e6:,.0f} MB" if size >= 1e6 else f"{size / 1e3:,.0f} kB"


def _print_local_models(rows: list[dict], as_json: bool) -> int:
    if as_json:
        print(json.dumps(rows, indent=2))
        return 0
    width = max(20, *(len(row["name"]) for row in rows))
    print(f"{'NAME':<{width}} {'STATE':<36} {'SIZE':>9} {'MEMORY':>8}  FOR")
    for row in rows:
        state = row["state"]
        if row["wanted"] and not row["installed"]:
            state = "in use, not downloaded yet"
        size = "?" if row["size"] is None else _megabytes(row["size"])
        memory = "?" if row["memory_gb"] is None else f"{row['memory_gb']:g} GB"
        print(f"{row['name']:<{width}} {state:<36} {size:>9} {memory:>8}  {row['use']}")
    return 0


def _print_pruned(items: list[dict], args) -> int:
    if args.json:
        print(json.dumps(items, indent=2))
    else:
        for item in items:
            verdict = "kept" if not item["deletable"] else "unused"
            if "deleted" in item:
                verdict = "deleted" if item["deleted"] else "NOT DELETED"
            print(f"{verdict:<12} {item['name']:<20} {_megabytes(item['size']):>9}  {item['why']}")
        doomed = sum(item["size"] for item in items if item["deletable"])
        if not any(item["deletable"] for item in items):
            print("nothing to delete")
        elif not args.yes:
            print(f"{_megabytes(doomed)} can go. Run it again with --yes to delete what is marked unused")
        if any(item["kind"] == "model" and not item["deletable"] for item in items):
            print("A model marked kept is deleted by name: istota local-models remove NAME")
    return 1 if any(item.get("deleted") is False for item in items) else 0


def cmd_doctor(args):
    """Run the runtime self-check and report.

    The operator-facing half of :mod:`istota.doctor`. Always probes: an operator
    on a host wants the binaries actually executed, unlike the config-load path
    that the ``probe`` flag exists for.

    ``--live`` adds :data:`doctor.LIVE_CHECKS`, which call the model and bill
    for it, so an operator who changed a model, key or provider need not wait
    for the ``self-check`` heartbeat to learn whether a task can run.

    Returns 1 if any check failed, so a script can branch on it. Warnings and
    skips are not failures — a skill that is not wired is not a broken install.
    """
    from . import doctor

    requested = Path(args.config) if args.config else None
    config = load_config(requested)
    # Doctor reads the CLI auth mode and the unconfigured brain kinds, which
    # each process resolves once (`resolve_process_auth`), never at load.
    from .llm.providers import resolve_process_auth
    resolve_process_auth(config)
    # A run that loaded no config file describes a default `Config`, not this
    # deployment, and says so nowhere (ISSUE-412). Render the one line that says
    # it and stop: there is no subset of such a run worth reading. Inside a task
    # this is the unconditional state — the config directory is bound into no
    # sandbox. `scope` is passed because `--scope image` is the one narrowing
    # flag the gate honours rather than swallows; `config_visibility` says why.
    scope = args.scope or ""
    gate = doctor.config_visibility(config, requested=requested, scope=scope)
    results = [gate] if gate is not None else doctor.run_checks(
        config,
        only=tuple(args.only or ()),
        scope=scope,
        deep=bool(args.deep),
        live=bool(args.live),
        probe=True,
    )
    # The renderers redact configured credential values out of `detail` and
    # `remedy` before anything is printed. `detail` carries observed paths and
    # raw exception text, and terminal output is where a pasted credential ends
    # up in a bug report.
    secrets = doctor.config_secrets(config)
    if args.json:
        print(doctor.render_json(results, secrets=secrets))
    else:
        print(doctor.render_text(results, secrets=secrets))
    return doctor.exit_code(results)


def cmd_cli_auth(args):
    """`istota cli-auth sync-credentials-file`: the one writer of the CLI's
    credentials file. Resolves the mode as the daemon would and makes the file
    agree with it; prints what it did and never the token."""
    import os

    from .llm.providers import OAUTH_TOKEN_VARIABLE, resolve_cli_auth
    from .sandbox.claude_runtime_env import credentials_file_path, sync_credentials_file

    config = load_config(Path(args.config) if args.config else None)
    mode = resolve_cli_auth(config, os.environ)
    token = (os.environ.get(OAUTH_TOKEN_VARIABLE) or "").strip()
    try:
        outcome = sync_credentials_file(mode, token)
    except OSError as exc:
        print(f"Error: could not write {credentials_file_path()}: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(f"Claude Code credentials file: {outcome} (auth: {mode or 'none'})")
    return 0


def _configured_user_or_exit(config, name: str) -> str:
    """The stored spelling of a configured user, or an error exit."""
    user_id = config.resolve_user_id(name)
    if user_id is None:
        print(f"Error: no configured user {name!r}", file=sys.stderr)
        sys.exit(1)
    return user_id


def cmd_task(args):
    """Submit a task directly."""
    from .executor import execute_task
    from .llm.providers import resolve_process_auth
    from .scheduler import _task_heartbeat
    config = load_config(Path(args.config) if args.config else None)
    args.user = _configured_user_or_exit(config, args.user)
    resolve_process_auth(config)

    if args.prompt:
        prompt = args.prompt
    else:
        # Read from stdin
        print("Enter task (Ctrl+D to submit):")
        prompt = sys.stdin.read().strip()

    if not prompt:
        print("Error: No prompt provided", file=sys.stderr)
        sys.exit(1)

    # Determine source type and conversation token
    if args.source_type:
        source_type = args.source_type
    elif args.conversation_token:
        source_type = "talk"
    else:
        source_type = "cli"

    use_context = not args.no_context

    # A dry run assembles the prompt, prints it, and leaves nothing behind.
    # It must short-circuit BEFORE create_task: a persisted `pending` row is
    # picked up by any running scheduler within a tick, so creating one and
    # only then consulting `--dry-run` meant the flag whose whole promise is
    # that nothing executes was queueing real, billed model work. `id=0` is
    # this codebase's marker for a task with no row behind it (the heartbeat
    # builds one the same way).
    if args.dry_run:
        # Nothing behind includes the database: with none present the prompt is
        # assembled without the reads that need it (ISSUE-571).
        with db.get_db_if_present(config.db_path) as conn:
            task = db.Task(
                id=0,
                status="pending",
                source_type=source_type,
                user_id=args.user,
                prompt=prompt,
                conversation_token=args.conversation_token,
            )
            user_resources = (
                db.get_user_resources(conn, args.user) if conn is not None else []
            )
            _success, result, _actions, _trace = execute_task(
                task,
                config,
                user_resources,
                dry_run=True,
                use_context=use_context,
                conn=conn,
            )
        print(result)
        return

    with db.get_db(config.db_path) as conn:
        try:
            task_id = db.create_task(
                conn,
                prompt=prompt,
                user_id=args.user,
                source_type=source_type,
                conversation_token=args.conversation_token,
            )
        except ValueError as e:
            # A configured id can still be one that names no directory of its
            # own (ISSUE-402): a refusal, not a traceback.
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        if args.execute:
            # Reserve before creation commits, so the scheduler never sees an
            # immediate task as pending while this process is executing it.
            db.update_task_status(conn, task_id, "running")
        print(f"Task created: {task_id}")

    if args.execute:
        # Execute immediately
        print("Executing task...")
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, task_id)
            user_resources = db.get_user_resources(conn, args.user) if task else []
        if task:
            # Match the scheduler: execution opens short write transactions for
            # skill selection and credential admission, so hold no caller DB.
            with _task_heartbeat(config, task_id):
                success, result, _actions, _trace = execute_task(
                    task,
                    config,
                    user_resources,
                    use_context=use_context,
                )
            with db.get_db(config.db_path) as conn:
                if success:
                    db.update_task_status(conn, task_id, "completed", result=result)
                else:
                    db.update_task_status(
                        conn, task_id, "failed", result=task.partial_result,
                        error=result, actions_taken=_actions,
                        execution_trace=_trace,
                    )
            if success:
                print("\n--- Result ---")
                print(result)
            else:
                print("\n--- Error ---", file=sys.stderr)
                print(result, file=sys.stderr)
                sys.exit(1)


def cmd_repl(args):
    """Launch the interactive terminal assistant (full-stack, streamed)."""
    from .llm.providers import resolve_process_auth
    from .repl import run_session

    config = load_config(Path(args.config) if args.config else None)

    user_id = args.user
    if user_id is None:
        # Default to the sole configured user, else the first admin who is one:
        # the admins file can name somebody who is no user.
        if len(config.users) == 1:
            user_id = next(iter(config.users))
        else:
            user_id = next(filter(config.resolve_user_id, sorted(config.admin_users)), None)
    if user_id is None:
        print(
            "Error: could not infer a user; pass -u/--user.", file=sys.stderr,
        )
        sys.exit(1)
    user_id = _configured_user_or_exit(config, user_id)
    # Checked once here rather than caught per turn: `db.create_task` refuses a
    # user id that cannot name a directory of its own (ISSUE-402), and a session
    # that accepted `-u` and then failed on every line is worse than one that
    # declines to start.
    if not is_scopable_user_id(user_id):
        print(
            f"Error: user {user_id!r} cannot name a per-user directory; it must "
            "be a non-empty path component other than '.' or '..'.",
            file=sys.stderr,
        )
        sys.exit(1)
    resolve_process_auth(config)

    run_session(
        config,
        user_id=user_id,
        token=args.token,
        workspace=args.workspace,
        model=args.model,
        effort=args.effort,
    )


def _default_env_file(args) -> Path:
    """Where ``serve`` reads a secrets env file from, if there is one.

    Sibling to an explicit ``-c`` config file, else
    ``~/.config/istota/istota.env``.
    """
    if getattr(args, "config", None):
        return Path(args.config).expanduser().parent / "istota.env"
    return Path.home() / ".config" / "istota" / "istota.env"


def cmd_apply(args):
    """Reconcile the config with a plan; 0 unchanged, 2 changed, 1 refused."""
    from istota import apply

    def err(line):
        print(line, file=sys.stderr)

    if args.json and not args.check:
        err("istota apply: --json goes with --check; nothing was written.")
        return apply.EXIT_ERROR
    if args.check:
        if args.format is not None:
            err("istota apply: --check uses --json, not --format; nothing was written.")
            return apply.EXIT_ERROR
        return apply.check(args.file, as_json=args.json, out=print, err=err, patches=args.patch, input_format=args.input_format)
    target = args.config or os.environ.get("ISTOTA_CONFIG_PATH")
    if not target:
        print(
            "istota apply: name the config file to reconcile with -c "
            "(or ISTOTA_CONFIG_PATH); nothing was written.",
            file=sys.stderr,
        )
        return apply.EXIT_ERROR
    return apply.run(
        args.file, Path(target), dry_run=args.dry_run, backup=args.backup,
        out=print, err=err,
        output_format=args.format or "text", users=args.user,
        continue_on_error=args.continue_on_error, prune=args.prune, prune_secrets=args.prune_secrets,
        secrets_file=args.secrets_file, patches=args.patch, input_format=args.input_format, actor=args.actor,
    )


def cmd_snapshot(args):
    """Export verified settings without opening the mutating config loader."""
    from istota.settings_plan import snapshot

    target = args.config or os.environ.get("ISTOTA_CONFIG_PATH")
    if not target:
        print("istota snapshot: name the config file with -c (or ISTOTA_CONFIG_PATH).", file=sys.stderr)
        return 1
    return snapshot.run(Path(target), output=args.output, output_format=args.format,
                        users=args.user, no_meta=args.no_meta, patches=args.patch,
                        out=print, err=lambda line: print(line, file=sys.stderr))


def _config_request_config(args):
    config = load_config(Path(args.config) if args.config else None)
    if config.config_path is None:
        raise SystemExit("istota config-request: no config.toml was found")
    return config


def cmd_config_request_take(args) -> int:
    """Claim the oldest pending config change and write the host's files.

    Prints the request id, or nothing when there is nothing to take, and
    exits 0 either way; the host loops until it prints nothing. A request that
    cannot be turned into files is recorded `refused` and prints nothing.
    """
    import hashlib
    import tomli

    from istota import apply
    from istota.config_editor import handoff, requests

    config = _config_request_config(args)
    config_path = Path(config.config_path)
    raw = config_path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    try:
        current = tomli.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomli.TOMLDecodeError):
        current = None
    admins = sorted(config.admin_users)
    managed = apply.read_managed(config_path.parent, fail_closed=True)
    with db.get_db(config.db_path) as conn:
        taken = requests.take(conn, digest, current_admins=admins, managed=managed)
    if taken is None:
        return 0
    try:
        plan, files, claude_code = handoff.build(taken, current)
        push = handoff.push_key(taken, plan["config"], config_dir=config_path.parent)
        handoff.write(Path(args.out), plan, files, claude_code, push)
    except (handoff.HandoffError, OSError) as exc:
        reason = str(exc) if isinstance(exc, handoff.HandoffError) else (
            f"the host's files could not be written: {exc.strerror or type(exc).__name__}"
        )
        with db.get_db(config.db_path) as conn:
            requests.finish(conn, taken.id, "refused", reason, current_admins=admins)
        print(f"istota config-request: request {taken.id} refused: {reason}", file=sys.stderr)
        return 0
    print(taken.id)
    return 0


def cmd_config_request_finish(args) -> int:
    """Record the host's outcome, with its output redacted, and notify the admins."""
    from istota.config_editor import handoff, requests

    config = _config_request_config(args)
    output_path = Path(args.output_file)
    try:
        output = output_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        output = ""
    output = handoff.redact_output(output, output_path.parent)
    try:
        with db.get_db(config.db_path) as conn:
            requests.finish(
                conn, args.id, args.status, output, current_admins=sorted(config.admin_users),
            )
    except requests.RequestStateError as exc:
        print(f"istota config-request: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_config_request_mark(args) -> int:
    """`taken` -> `building`, while the host builds the image the change needs."""
    from istota.config_editor import requests

    config = _config_request_config(args)
    try:
        with db.get_db(config.db_path) as conn:
            requests.mark(conn, args.id, args.status)
    except requests.RequestStateError as exc:
        print(f"istota config-request: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_migrate(args):
    """Reached only when a global option came first; `main` peels the usual form."""
    print(
        "istota migrate: put nothing before the verb, e.g. "
        "`istota migrate import-bare-metal --help`.",
        file=sys.stderr,
    )
    return 64


def cmd_setup(args):
    """First-run setup of the stack, inside the image."""
    from . import setup_wizard

    try:
        rc = setup_wizard.run_setup(args)
    except setup_wizard.SetupError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(exc.exit_code)
    except KeyboardInterrupt:  # pragma: no cover - interactive
        print("\nSetup cancelled.", file=sys.stderr)
        sys.exit(1)
    sys.exit(rc)


def cmd_serve(args):
    """Combined local launcher: scheduler loop + web server in one process."""
    from . import serve

    # Propagate an explicit -c path to the web app, which loads its own config
    # via load_config() (no arg) in its lifespan — ISTOTA_CONFIG_PATH is the
    # documented way to point it at a non-standard config location.
    import os
    if args.config:
        os.environ["ISTOTA_CONFIG_PATH"] = str(Path(args.config).expanduser())

    # Source the secrets env file (native API key, session secret, …) BEFORE
    # load_config so its env overrides apply. Non-clobbering.
    env_file = Path(args.env_file).expanduser() if args.env_file else _default_env_file(args)
    n = serve.load_env_file(env_file)
    config = load_config(Path(args.config) if args.config else None)
    setup_logging(config, verbose=args.verbose, daemon_mode=True)
    if n:
        print(f"Loaded {n} value(s) from {env_file}")

    host = args.host or "127.0.0.1"
    port = args.port  # None → serve uses config.web.port
    try:
        serve.run_serve(config, host=host, port=port)
    except serve.ServeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:  # pragma: no cover - interactive
        sys.exit(0)


def cmd_run(args):
    """Run the scheduler once (process pending tasks)."""
    from .llm.providers import resolve_process_auth
    from .scheduler import check_briefings, dry_run_tasks, process_one_task
    config = load_config(Path(args.config) if args.config else None)
    resolve_process_auth(config)

    if args.dry_run:
        if args.briefings:
            print("Due briefings are not queued by a dry run")
        rendered = dry_run_tasks(config, limit=1 if args.once else None)
        print(f"Rendered {rendered} task(s)" if rendered else "No pending tasks")
        return

    if args.briefings:
        # Check and queue briefings
        briefing_tasks = check_briefings(config.db_path, config)
        if briefing_tasks:
            print(f"Queued {len(briefing_tasks)} briefing(s)")
        else:
            print("No briefings due")

    # Process tasks
    processed = 0
    while True:
        result = process_one_task(config)
        if result is None:
            break
        task_id, success = result
        status = "completed" if success else "failed"
        print(f"Task {task_id}: {status}")
        processed += 1

        if args.once:
            break

    if processed == 0:
        print("No pending tasks")
    else:
        print(f"Processed {processed} task(s)")

    # process_one_task may have lazily started the persistent asyncio runtime
    # (Talk delivery via run_coro). Stop it so the shared httpx client closes
    # cleanly rather than being dropped on interpreter exit. No-op if unused.
    from .async_runtime import reset_async_runtime

    reset_async_runtime()


def _print_unmeasured(unmeasured, unmeasured_since, since, applicable=True):
    """The `istota usage` trailer for prompt tasks that recorded no usage."""
    if not applicable:
        print(
            "\nUnmeasured tasks not applicable: --model and a non-task --origin "
            "select usage rows, which an unmeasured task does not have."
        )
    elif unmeasured:
        where = (
            f"since {unmeasured_since[:10]}, the task-retention cutoff,"
            if unmeasured_since != since else "in this window"
        )
        print(
            f"\n{unmeasured} prompt task(s) {where} recorded no usage "
            "(a synthetic zero would drag every average)."
        )
    elif unmeasured is None:
        print(
            "\nUnmeasured tasks unknown: the window ends before the "
            f"task-retention cutoff ({unmeasured_since[:10]})."
        )


def cmd_usage(args):
    """Report token and cost usage. Operator-facing; run from the shell."""
    import json as _json

    config = load_config(Path(args.config) if args.config else None)

    try:
        since, until, since_sql, until_sql = usage_window(args)
    except ValueError as e:
        print(str(e) if str(e).startswith("--") else "Dates must be YYYY-MM-DD")
        return 1

    filters = dict(
        since=since, until=until, user_id=args.user, brain_kind=args.brain,
        source_type=args.source, origin=args.origin, model=args.model,
    )

    try:
        with db.get_db(config.db_path) as conn:
            if args.by:
                groups = db.usage_summary(conn, group_by=args.by, **filters)
            else:
                groups = [db.usage_summary(conn, **filters)]
                groups[0]["key"] = "all"
            # The same window the table above describes, in the format `tasks`
            # stores, raised to the task-retention floor where it reaches
            # past it. Deriving it separately is how the trailer came to say
            # "in this window" about a different one.
            unmeasured_sql, unmeasured_since, covered = unmeasured_window(
                since, since_sql, until_sql, config.scheduler.task_retention_days,
            )
            # An unmeasured task has no model, and its origin is `task` by
            # definition; counting it under either filter would describe
            # different tasks from the table's (ISSUE-681).
            applicable = not args.model and args.origin in (None, "", "task")
            unmeasured = db.unmeasured_task_count(
                conn, since=unmeasured_sql, until=until_sql, user_id=args.user,
                source_type=args.source, brain_kind=args.brain,
                brain_config=config.brain,
            ) if covered and applicable else None
    except db.sqlite3.OperationalError as e:
        if "no such table" in str(e):
            print(
                "No usage data yet — the task_usage table is created on the "
                "next database open. Restart the daemon, or run `istota init`."
            )
            return 1
        raise

    if args.json:
        # Deliberately exempt from the cost-render rule: `cost_basis` travels
        # with the figure, so a consumer can apply its own. Suppressing the
        # field here would force it to re-derive what is already known — the
        # suppression is a rendering rule, not a data rule.
        print(_json.dumps({
            "since": since, "until": until,
            "group_by": args.by, "unmeasured_tasks": unmeasured,
            "unmeasured_since": unmeasured_since, "groups": groups,
        }, indent=2, default=str))
        return 0

    if not any(g["rows"] for g in groups):
        print("No usage recorded in this window.")
        _print_unmeasured(unmeasured, unmeasured_since, since, applicable)
        return 0

    label = {"day": "Day", "user": "User", "model": "Model", "source": "Source",
             "brain": "Brain", "origin": "Origin"}.get(args.by, "")

    # Two column blocks, visually separated, because the two groups of measures
    # are not comparable: the first sums across requests, the second is a first
    # and a max over per-request prompt sizes.
    header = (
        # Wide enough for a 30-day fleet total with separators — 15 columns
        # holds 999,999,999,999, where 12 overflowed at a billion and shifted
        # every column after it.
        f"{label or 'Totals':<22} {'Rows':>6} {'Billed in':>15} {'Cache rd':>15} "
        f"{'Cache wr':>15} {'Output':>12} {'Hit%':>6} {'Cost':>16}"
    )
    print(header)
    print("-" * len(header))
    for g in groups:
        key = str(g.get("key") or "")[:22]
        print(
            f"{key:<22} {g['rows']:>6} {fmt_int(g['billed_input_tokens']):>15} "
            f"{fmt_int(g['cache_read_tokens']):>15} "
            f"{fmt_int(g['cache_write_tokens']):>15} "
            f"{fmt_int(g['output_tokens']):>12} "
            f"{g['cache_hit_rate'] * 100:>5.1f}% {render_cost(g['cost_by_basis']):>16}"
        )

    print()
    ctx_header = (
        f"{label or 'Context':<22} {'Measured':>9} {'Avg initial':>13} "
        f"{'Avg peak':>13} {'Peak % of window':>18}"
    )
    print(ctx_header)
    print("-" * len(ctx_header))
    for g in groups:
        key = str(g.get("key") or "")[:22]
        window = g.get("avg_context_window")
        peak = g.get("avg_peak_context_tokens")
        # `peak is not None`, not truthiness: a measured peak of 0 is a real
        # 0.0%, and the whole point of the nullable columns is that only NULL
        # means unmeasured.
        pct = (
            f"{peak / window * 100:.1f}%"
            if window and peak is not None
            else COST_PLACEHOLDER
        )
        print(
            f"{key:<22} {g['context_rows']:>9} "
            f"{fmt_context(g.get('avg_initial_context_tokens')):>13} "
            f"{fmt_context(peak):>13} {pct:>18}"
        )

    _print_unmeasured(unmeasured, unmeasured_since, since, applicable)
    return 0


def cmd_list(args):
    """List tasks."""
    config = load_config(Path(args.config) if args.config else None)

    with db.get_db(config.db_path) as conn:
        tasks = db.list_tasks(
            conn,
            status=args.status,
            user_id=args.user,
            limit=args.limit,
        )

    if not tasks:
        print("No tasks found")
        return

    for t in tasks:
        # Skill-tasks and command-tasks don't have a prompt; fall back to
        # whichever shape was actually populated so the operator sees what
        # ran. Mirrored in cmd_show.
        if t.prompt:
            label = t.prompt
        elif t.skill:
            args_label = (t.skill_args or "").strip()
            label = f"<skill:{t.skill}> {args_label}".rstrip()
        elif t.command:
            label = f"<cmd> {t.command}"
        else:
            label = ""
        preview = label[:60] + "..." if len(label) > 60 else label
        preview = preview.replace("\n", " ")
        print(f"[{t.id}] {t.status:20} {t.user_id:15} {preview}")


def cmd_show(args):
    """Show task details."""
    config = load_config(Path(args.config) if args.config else None)

    with db.get_db(config.db_path) as conn:
        task = db.get_task(conn, args.task_id)
        if not task:
            print(f"Task {args.task_id} not found", file=sys.stderr)
            sys.exit(1)

        logs = db.get_task_logs(conn, args.task_id)

    print(f"Task ID: {task.id}")
    print(f"Status: {task.status}")
    print(f"User: {task.user_id}")
    print(f"Source: {task.source_type}")
    print(f"Created: {task.created_at}")
    print(f"Attempts: {task.attempt_count}/{task.max_attempts}")
    if task.prompt:
        print(f"\nPrompt:\n{task.prompt}")
    elif task.skill:
        print(f"\nSkill: {task.skill}")
        if task.skill_args:
            print(f"Skill args: {task.skill_args}")
    elif task.command:
        print(f"\nCommand:\n{task.command}")

    if task.result:
        print(f"\nResult:\n{task.result}")
    if task.error:
        print(f"\nError:\n{task.error}")
    if task.confirmation_prompt:
        print(f"\nPending confirmation:\n{task.confirmation_prompt}")

    if logs:
        print("\nLogs:")
        for log in logs:
            print(f"  [{log['level']}] {log['timestamp']}: {log['message']}")


def _coerce_extras_value(raw: str):
    """Best-effort coerce a CLI ``key=value`` string to its natural Python type.

    Operators shouldn't have to learn JSON quoting just to pass an integer
    like ``default_radius=75`` or a bool like ``reconcile_enabled=true``. We try
    JSON first (handles ints, floats, bools, null, lists, dicts) and fall
    back to a plain string. Mirrors how TOML would have parsed the same
    field.
    """
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw


def resource_ensure_extras(args) -> "dict[str, object] | None":
    """Assemble the extras payload from CLI flags.

    Returns ``None`` when the operator hasn't expressed an intent — neither
    ``--extras`` nor ``--extras-json`` nor ``--extras-clear`` was passed.
    Returns ``{}`` when ``--extras-clear`` is set or ``--extras-json``
    decodes to an empty dict. Otherwise returns the assembled dict.
    """
    extras_json = getattr(args, "extras_json", None)
    extras_kv = getattr(args, "extras", None)
    extras_clear = getattr(args, "extras_clear", False)

    if extras_clear:
        return {}

    if extras_json is not None:
        try:
            decoded = json.loads(extras_json)
        except json.JSONDecodeError:
            raise ValueError("--extras-json is not valid JSON") from None
        if not isinstance(decoded, dict):
            raise ValueError("--extras-json must decode to a JSON object")
        return decoded

    if extras_kv:
        result: dict[str, object] = {}
        for pair in extras_kv:
            if "=" not in pair:
                raise ValueError("--extras pair must be key=value")
            key, _, value = pair.partition("=")
            key = key.strip()
            if not key:
                raise ValueError("--extras key cannot be empty")
            result[key] = _coerce_extras_value(value)
        return result

    return None


def _build_resource_extras(args):
    try:
        return resource_ensure_extras(args)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


def cmd_resource(args):
    """Manage user resources."""
    config = load_config(Path(args.config) if args.config else None)

    if args.action == "list":
        # Show config-defined resources
        user_config = config.get_user(args.user)
        if user_config and user_config.resources:
            print(f"Config resources for {args.user}:")
            for r in user_config.resources:
                print(f"  [config] {r.type:12} {r.path:40} {r.permissions:6} {r.name or ''}")
        else:
            print(f"No config resources for {args.user}")

        # Show DB resources (shared_file entries from auto-organizer)
        with db.get_db(config.db_path) as conn:
            db_resources = db.get_user_resources(conn, args.user)
        if db_resources:
            print("\nDynamic resources (DB):")
            for r in db_resources:
                print(f"  [{r.id:4}] {r.resource_type:12} {r.resource_path:40} {r.permissions:6} {r.display_name or ''}")

    elif args.action == "add":
        if not all([args.type, args.path]):
            print("Error: --type and --path required for add", file=sys.stderr)
            sys.exit(1)
        with db.get_db(config.db_path) as conn:
            resource_id = db.add_user_resource(
                conn,
                user_id=args.user,
                resource_type=args.type,
                resource_path=args.path,
                display_name=args.name,
                permissions=args.permissions or "read",
            )
            print(f"Resource added to DB: {resource_id}")
            print("Note: For permanent resources, prefer `istota resource ensure`.")

    elif args.action == "ensure":
        if not args.type:
            print("Error: --type is required for ensure", file=sys.stderr)
            sys.exit(1)

        # folder is the only declarable type after the Resources sunset and
        # always requires an explicit --path (a folder mount without a path is
        # meaningless; the old module-shaped pseudo-path default is gone).
        if not args.path:
            print(
                "Error: --path is required for folder resources",
                file=sys.stderr,
            )
            sys.exit(1)
        resource_path = args.path
        display_name = args.name
        permissions = args.permissions or "read"
        new_extras = _build_resource_extras(args)

        kwargs: dict[str, object] = {
            "user_id": args.user,
            "resource_type": args.type,
            "resource_path": resource_path,
            "display_name": display_name,
            "permissions": permissions,
        }
        if new_extras is not None:
            kwargs["extras"] = new_extras
        with db.get_db(config.db_path) as conn:
            _, state = db.upsert_user_resource(conn, **kwargs)

        print(f"Resource ensured for {args.user!r}: type={args.type} path={resource_path}")
        print(f"STATE: {state}")


def run_briefing_schedule(
    config,
    action,
    *,
    user=None,
    name=None,
    cron=None,
    title="",
    conversation_token=None,
    output=None,
    disabled=False,
):
    """Core of ``istota briefings schedule`` (framework ``briefing_configs``).

    Shared by the deprecated ``istota briefing`` shim (``cmd_briefing``) and the
    unified ``istota briefings schedule`` command (``cli_briefings``). Manages
    *schedule + delivery* only — content blocks live in the module DB.
    """
    from . import user_briefings as _ub

    if action == "list":
        found = False
        db_rows = _ub.list_briefings(config.db_path)
        held = {(r.user_id, r.name) for r in db_rows if r.admin_hold_at}
        for user_id, user_config in config.users.items():
            if user and user_id != user:
                continue
            if not user_config.briefings:
                continue
            found = True
            for b in user_config.briefings:
                note = " (held by an administrator)" if (user_id, b.name) in held else ""
                print(f"{user_id:15} {b.name:10} {b.cron:15} -> {b.conversation_token}{note}")
        disabled_rows = [r for r in db_rows if not r.enabled]
        if user:
            disabled_rows = [r for r in disabled_rows if r.user_id == user]
        if disabled_rows:
            print("\nDisabled briefings (DB):")
            for r in disabled_rows:
                print(f"  {r.user_id:15} {r.name:10} {r.cron:15} -> {r.conversation_token}")
        if not found and not disabled_rows:
            print("No briefings configured")
        return

    if action == "ensure":
        if not user or not name or not cron:
            print("Error: --user, --name, and --cron are required for ensure", file=sys.stderr)
            sys.exit(1)

        from .transport import parse_output_target
        from .transport.route_checks import briefing_output
        stored = _ub.get_briefing(config.db_path, user, name)
        if stored is not None and not output and not conversation_token:
            conversation_token = stored.conversation_token
        output = briefing_output(config, output, conversation_token, stored)
        talk_leaf = any(d.surface == "talk" for d in parse_output_target(output))
        if talk_leaf and not conversation_token:
            print(
                f"Error: --conversation-token is required when --output is {output!r}",
                file=sys.stderr,
            )
            sys.exit(1)

        try:
            briefing, state = _ub.ensure_briefing(
                config.db_path,
                user_id=user,
                name=name,
                cron=cron,
                title=title or "",
                conversation_token=conversation_token or "",
                output=output,
                enabled=not disabled,
            )
        except ValueError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

        print(
            f"Briefing ensured for {user!r}: name={briefing.name} cron={briefing.cron!r} "
            f"title={briefing.title or '(derived)'} "
            f"output={briefing.output} enabled={briefing.enabled}"
        )
        print(f"STATE: {state}")
        return

    if action == "delete":
        if not user or not name:
            print("Error: --user and --name are required for delete", file=sys.stderr)
            sys.exit(1)
        removed = _ub.delete_briefing(config.db_path, user, name)
        if removed:
            print(f"Schedule deleted: user={user} name={name}. "
                  "Its content blocks and past editions stay.")
        else:
            print(f"No briefing found: user={user} name={name}")
            sys.exit(1)
        return


def cmd_briefing(args):
    """Manage briefing configurations (deprecated: use `istota briefings schedule`)."""
    print(
        "Note: `istota briefing` is deprecated; use `istota briefings schedule` instead.",
        file=sys.stderr,
    )
    config = load_config(Path(args.config) if args.config else None)
    run_briefing_schedule(
        config,
        args.action,
        user=args.user,
        name=args.name,
        cron=args.cron,
        conversation_token=args.conversation_token,
        output=args.output,
        disabled=args.disabled,
    )


def cmd_job_run(args):
    """Queue a user's scheduled job, or with ``--briefing`` a briefing, now.

    The same path as `!retry` on a failed occurrence and the bell's Run-now
    action (ISSUE-632), with the same guards: nothing while an occurrence is in
    flight, one manual run per cooldown, no `_module.*` job, no `once` job waiting
    for approval. The daemon runs the queued task; this only creates it.
    """
    from .scheduler import run_briefing_now, run_scheduled_job_now

    config = load_config(Path(args.config) if args.config else None)
    with db.get_db(config.db_path) as conn:
        if args.briefing:
            task_id, refusal = run_briefing_now(conn, config, args.user, args.name)
        else:
            job = db.get_scheduled_job_by_name(conn, args.user, args.name)
            if job is None:
                print(f"No scheduled job {args.name!r} for user {args.user!r}.",
                      file=sys.stderr)
                sys.exit(1)
            task_id, refusal = run_scheduled_job_now(conn, config, job)
    if task_id is None:
        print(refusal, file=sys.stderr)
        sys.exit(1)
    print(f"Queued as task #{task_id}.")


def cmd_secret(args):
    """Manage secrets; file import/export requires the operator terminal."""
    from istota.credentials import store as secrets_store
    from istota.credentials.schema import all_known_services, known_service_keys

    config = load_config(Path(args.config) if args.config else None)
    db_path = config.db_path

    if args.action == "vault-new":
        _cmd_secret_vault_new(config, args)
        return
    if args.action == "retire":
        _cmd_secret_retire(config, args)
        return
    if args.action in ("export", "import"):
        _cmd_secret_file(config, args)
        return

    if args.action == "list":
        if not args.user:
            print("Error: --user is required for list", file=sys.stderr)
            sys.exit(1)
        stored = secrets_store.list_user_services(db_path, args.user)
        if not stored:
            print(f"No secrets stored for {args.user!r}.")
            return
        print(f"Secrets stored for {args.user!r}:")
        for service in sorted(stored):
            for entry in stored[service]:
                ts = entry.get("updated_at") or "?"
                print(f"  {service:20} {entry['key']:20} updated_at={ts}")
        return

    # ensure / remove both need (user, service, key).
    if not args.user or not args.service or not args.key:
        print("Error: --user, --service, and --key are required", file=sys.stderr)
        sys.exit(1)

    # The index adds each skill plugin's `plugin_*` services to the registry.
    from istota.skills._loader import load_skill_index

    skill_index = load_skill_index(config.skills_dir, config.bundled_skills_dir)
    schema = all_known_services(skill_index)
    if args.service not in schema:
        print(
            f"Error: unknown service {args.service!r} "
            f"(known: {', '.join(sorted(schema))})",
            file=sys.stderr,
        )
        sys.exit(1)

    valid_keys = known_service_keys(skill_index)[args.service]
    if not valid_keys:
        print(
            f"Error: service {args.service!r} has no operator-writable keys "
            "(OAuth-only — use the web UI's Connect button)",
            file=sys.stderr,
        )
        sys.exit(1)
    from istota.credentials.schema import service_accepts_key

    if not service_accepts_key(args.service, args.key, skill_index=skill_index):
        print(
            f"Error: unknown key {args.key!r} for service {args.service!r} "
            f"(known: {', '.join(sorted(valid_keys))})",
            file=sys.stderr,
        )
        sys.exit(1)

    if args.action == "ensure":

        value = args.value
        if args.value_stdin:
            if value is not None:
                print("Error: pass --value or --value-stdin, not both", file=sys.stderr)
                sys.exit(1)
            value = _read_secret_stdin()
        if not value:
            print("Error: --value or --value-stdin is required for ensure", file=sys.stderr)
            sys.exit(1)
        from istota.credentials.schema import value_refusal

        refusal = value_refusal(args.service, args.key, value)
        # The value already stored is left alone, so a repeated run stays a no-op.
        if refusal and value != secrets_store.get_secret(db_path, args.user, args.service, args.key):
            print(f"Error: {refusal}", file=sys.stderr)
            sys.exit(1)
        state = secrets_store.upsert_secret(
            db_path, args.user, args.service, args.key, value,
        )
        print(f"Secret ensured for {args.user!r}: service={args.service} key={args.key}")
        print(f"STATE: {state}")
        return

    if args.action == "remove":
        if args.service == "vault_entries":
            from istota import db
            from istota.credentials import generated
            from istota.credentials.broker.bindings import credential_name
            with db.get_db(db_path) as conn:
                owner = credential_name(conn, args.user, args.key or "")
                if generated.is_generated(conn, args.user, owner):
                    print(f"Error: {owner} was generated by Istota; use `istota secret retire`",
                          file=sys.stderr)
                    sys.exit(1)
        removed = secrets_store.delete_secret(
            db_path, args.user, args.service, args.key,
        )
        state = "removed" if removed else "noop"
        print(f"Secret remove for {args.user!r}: service={args.service} key={args.key}")
        print(f"STATE: {state}")
        return


#: Above any credential the store holds; a bound, so a runaway pipe is refused.
_SECRET_STDIN_LIMIT = 1 << 20


def _read_secret_stdin() -> str:
    """The whole of stdin less one line ending, as `--password-stdin` reads a line."""
    value = sys.stdin.read(_SECRET_STDIN_LIMIT + 1)
    if len(value) > _SECRET_STDIN_LIMIT:
        print("Error: the value on stdin is over 1 MiB", file=sys.stderr)
        sys.exit(1)
    return value.removesuffix("\n").removesuffix("\r")


#: `istota mail-account ensure` options, each mapped onto the store field of
#: the same name. An option left off keeps the stored value.
_MAIL_ACCOUNT_OPTIONS = (
    "label", "permission", "imap_host", "imap_port", "imap_security",
    "imap_username", "default_folder", "smtp_host", "smtp_port", "smtp_security",
    "smtp_same_login", "smtp_username", "from_address", "from_name",
    "sent_folder", "enabled",
)


def _mail_account_context(args):
    """Config and a known user, or an error exit."""
    config = load_config(Path(args.config) if args.config else None)
    args.user = _configured_user_or_exit(config, args.user)
    return config


def _mail_account_fail(error) -> None:
    where = f" ({error.field})" if getattr(error, "field", None) else ""
    print(f"Error: {error}{where}", file=sys.stderr)
    sys.exit(1)


def _mail_account_or_exit(conn, args):
    from istota.mail import accounts

    account = accounts.get_account(conn, args.user, args.slug)
    if account is None:
        print(f"Error: {args.user!r} has no mail account {args.slug!r}", file=sys.stderr)
        sys.exit(1)
    return account


def cmd_mail_account_list(args):
    """List a user's mail accounts. Never prints a password."""
    from istota.mail import accounts

    config = _mail_account_context(args)
    with db.get_db(config.db_path) as conn:
        rows = accounts.list_accounts(conn, args.user)
    if args.json:
        print(json.dumps([
            {
                "id": a.id, "slug": a.slug, "label": a.label,
                "permission": a.permission, "enabled": a.enabled,
                "imap_host": a.imap_host, "imap_port": a.imap_port,
                "imap_security": a.imap_security, "imap_username": a.imap_username,
                "default_folder": a.default_folder,
                "smtp": None if a.smtp_host is None else {
                    "host": a.smtp_host, "port": a.smtp_port,
                    "security": a.smtp_security, "same_login": a.smtp_same_login,
                    "username": a.smtp_username,
                },
                "from_address": a.from_address, "from_name": a.from_name,
                "sent_folder": a.sent_folder,
                "imap_password_set": a.has_imap_password,
                "smtp_password_set": a.has_smtp_password,
                "pending_drafts": a.pending_drafts,
            }
            for a in rows
        ], indent=2))
        return
    if not rows:
        print(f"No mail accounts for {args.user!r}.")
        return
    for a in rows:
        smtp = f"{a.smtp_host}:{a.smtp_port}" if a.smtp_host else "-"
        state = "enabled" if a.enabled else "disabled"
        print(
            f"  {a.slug:20} {a.permission:9} {state:8} "
            f"imap={a.imap_host}:{a.imap_port} smtp={smtp} "
            f"imap_password={'set' if a.has_imap_password else 'missing'}"
        )


def cmd_mail_account_ensure(args):
    """Create or update an account by slug; prints `STATE: created|updated|noop`."""
    from istota.mail import accounts

    config = _mail_account_context(args)
    fields = {}
    for name in _MAIL_ACCOUNT_OPTIONS:
        value = getattr(args, name)
        if value is not None:
            fields[name] = value
    if args.no_smtp:
        fields["smtp_host"] = None
    try:
        with db.get_db(config.db_path) as conn:
            account, state = accounts.ensure_account(
                conn, args.user, slug=args.slug, rename_to=args.rename_to,
                max_accounts=config.mail_accounts.max_per_user, **fields,
            )
    except accounts.MailAccountError as e:
        _mail_account_fail(e)
    print(f"Mail account ensured for {args.user!r}: slug={account.slug} id={account.id}")
    print(f"STATE: {state}")


def cmd_mail_account_set_password(args):
    """Store an account's IMAP or SMTP password, read from stdin only."""
    from istota.credentials.store import SecretKeyMissingError, SecretKeyTooWeakError
    from istota.mail import accounts

    config = _mail_account_context(args)
    which = "smtp" if args.smtp else "imap"
    value = _read_secret_stdin()
    if not value:
        print("Error: no password on stdin", file=sys.stderr)
        sys.exit(1)
    try:
        with db.get_db(config.db_path) as conn:
            account = _mail_account_or_exit(conn, args)
            state = accounts.set_password(conn, args.user, account.id, which, value)
    except accounts.MailAccountError as e:
        _mail_account_fail(e)
    except (SecretKeyMissingError, SecretKeyTooWeakError):
        print("Error: the master key (ISTOTA_SECRET_KEY) is not available", file=sys.stderr)
        sys.exit(1)
    print(f"{which.upper()} password stored for {args.user!r}: slug={args.slug}")
    print(f"STATE: {state}")


def cmd_mail_account_clear_password(args):
    from istota.mail import accounts

    config = _mail_account_context(args)
    which = "smtp" if args.smtp else "imap"
    with db.get_db(config.db_path) as conn:
        account = _mail_account_or_exit(conn, args)
        removed = accounts.clear_password(conn, args.user, account.id, which)
    print(f"{which.upper()} password cleared for {args.user!r}: slug={args.slug}")
    print(f"STATE: {'removed' if removed else 'noop'}")


def cmd_mail_account_remove(args):
    """Remove an account, its passwords and its pending drafts."""
    from istota.mail import accounts

    config = _mail_account_context(args)
    with db.get_db(config.db_path) as conn:
        account = accounts.get_account(conn, args.user, args.slug)
        removed = account is not None and accounts.delete_account(
            conn, args.user, account.id, by="cli",
        )
    if removed:
        print(
            f"Removed mail account {args.slug!r} for {args.user!r}; "
            f"discarded {account.pending_drafts} pending draft(s)."
        )
    else:
        print(f"No mail account {args.slug!r} for {args.user!r} (nothing to remove).")
    print(f"STATE: {'removed' if removed else 'noop'}")


def cmd_mail_account_test(args):
    """The Settings page's connection test, run in this process. Exit 1 on failure."""
    from istota.mail import account_tests

    config = _mail_account_context(args)
    with db.get_db(config.db_path) as conn:
        account = _mail_account_or_exit(conn, args)
    result = account_tests.run_test(config, args.user, account.id)
    for line in result["lines"]:
        print(f"  {line['step']}: {'ok' if line['ok'] else 'failed'}: {line['message']}")
    print(f"RESULT: {'ok' if result['ok'] else 'failed'}")
    if not result["ok"]:
        sys.exit(1)


# Refusals with fixed text, safe to print. Any other error is named by type alone.
_SECRET_FILE_REFUSALS = {
    "export_empty": "this user has no credentials to export",
    "export_value_unavailable": "a stored credential cannot be decrypted. "
                                "The master key is not the one it was saved with",
    **{text: text for text in (
        "--out is required", "a source file is required", "source file exceeds the import limit",
        "source key file exceeds the import limit", "another file is being opened",
        "the file's key derivation needs too much memory",
        "The file is encrypted with Twofish, which Istota does not read. "
        "Save it again with AES or ChaCha20.")},
}


def _cmd_secret_file(config, args) -> None:
    """Import or export credentials at the operator's terminal."""
    import getpass
    import os
    from istota.credentials import audit, kdbx_export, kdbx_import, kdbx_worker, names, store

    if not args.user or args.user not in config.users:
        print("Error: a configured --user is required", file=sys.stderr)
        sys.exit(1)
    refusal = names.vault_isolation_refusal(config, args.user)
    if refusal:
        print(f"Error: {refusal}", file=sys.stderr)
        sys.exit(1)
    if not sys.stdout.isatty() or (args.action == "import" and not sys.stdin.isatty()):
        print("Error: credential import and export require a terminal", file=sys.stderr)
        sys.exit(1)
    try:
        if args.action == "export":
            if not args.out:
                raise ValueError("--out is required")
            password = kdbx_export.generate_export_password()
            data, summary = kdbx_export.build_kdbx(config.db_path, args.user,
                password=password, keyfile=None, options=kdbx_export.INTERACTIVE)
            fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as out:
                out.write(data)
            with db.get_db(config.db_path) as conn:
                audit.record(conn, args.user, action="export", actor="cli",
                             detail={"credentials": summary.credentials})
            print(f"Exported {summary.credentials} credentials.")
            print(f"Export password (shown once, save it now): {password}")
        else:
            if not args.path:
                raise ValueError("a source file is required")
            with open(args.path, "rb") as source:
                data = source.read(kdbx_import.VAULT_READ_CAP_BYTES + 1)
            if len(data) > kdbx_import.VAULT_READ_CAP_BYTES:
                raise ValueError("source file exceeds the import limit")
            keyfile = None
            if args.keyfile:
                with open(args.keyfile, "rb") as source:
                    keyfile = source.read(4097)
                if len(keyfile) > 4096:
                    raise ValueError("source key file exceeds the import limit")
            passphrase = getpass.getpass("KeePass passphrase: ")
            preview = kdbx_import.preview(config.db_path, args.user, data, passphrase, keyfile=keyfile)
            for item in preview.items:
                print(f"{item.status}: {names.label_for_display(item.name)}")
                for verb, fields in (("keeps the stored", item.kept_fields),
                                     ("removes the stored", item.removed_fields)):
                    if fields:
                        labels = ", ".join(names.label_for_display(field) for field in fields)
                        print(f"  {verb} {labels}")
                if item.gets_access:
                    print("  gets access in all rooms and in scheduled tasks when imported")
            selected = [item.name for item in preview.items if item.status == "new"
                        or (args.include_changed and item.status == "changed")]
            if not selected:
                print("No credentials selected for import.")
                return
            result = kdbx_import.apply(config.db_path, args.user, data, passphrase,
                selected=selected, expected_digest=preview.digest, actor="import", keyfile=keyfile)
            print(f"Imported {len(result.imported)} credentials.")
            if result.granted:
                labels = ", ".join(names.label_for_display(name) for name in result.granted)
                print(f"New access in all rooms and in scheduled tasks: {labels}")
    except store.SecretKeyMissingError:
        print(f"Error: credential {args.action} failed: the credential store has no usable "
              "master key (missing, or shorter than 32 characters)", file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, names.VaultError, kdbx_worker.WorkerError) as exc:
        # Exceptions from parsers and paths can contain caller-supplied data.
        refusal = _SECRET_FILE_REFUSALS.get(str(exc))
        reason = f": {refusal}" if refusal else f" ({type(exc).__name__})"
        print(f"Error: credential {args.action} failed{reason}", file=sys.stderr)
        sys.exit(1)


def _cmd_secret_vault_new(config, args) -> None:
    """Create a generated credential directly in the encrypted table."""
    from istota import db
    from istota.credentials import generated
    from istota.credentials import names as secrets_vault

    if not args.user or args.user not in config.users or not args.slug:
        print("Error: vault-new needs a configured --user and --slug", file=sys.stderr)
        sys.exit(1)
    refusal = secrets_vault.vault_isolation_refusal(config, args.user)
    if refusal:
        print(f"Error: {refusal}", file=sys.stderr)
        sys.exit(1)
    names = secrets_vault.generated_entry_names(args.slug)
    if secrets_vault.slug_name((args.slug,)) != args.slug or any(name is None for name in names):
        print("Error: --slug must be lowercase letters, digits and underscores, and short",
              file=sys.stderr)
        sys.exit(1)
    policy = secrets_vault.PasswordPolicy(
        length=args.length,
        require_symbols=not args.no_symbols,
        allow_symbols=not args.no_symbols,
    )
    try:
        password = secrets_vault.generate_password(policy)
    except secrets_vault.VaultError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    addresses = config.users[args.user].email_addresses
    username = args.username if args.username is not None else (addresses[0] if addresses else "")
    if any(value != value.strip() for value in (username, args.url or "")):
        print("Error: --username and --url cannot have surrounding whitespace", file=sys.stderr)
        sys.exit(1)
    try:
        with db.get_db(config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            generated.create(conn, args.user, name=names[0], username=username,
                             password=password, url=args.url or "")
    except generated.GeneratedCredentialError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    print(f"Created credential: {names[0]}")
    print(f"Username name: {names[1]}")
    print(f"URL name: {names[2]}")


def _cmd_secret_retire(config, args) -> None:
    """Retire a generated credential: its rows, its grant and its KeePass copy."""
    from istota.credentials import generated

    if not args.user or args.user not in config.users or not args.name:
        print("Error: retire needs a configured --user and --name", file=sys.stderr)
        sys.exit(1)
    if not args.yes:
        print(f"Error: retiring {args.name} cannot be undone; pass --yes to confirm",
              file=sys.stderr)
        sys.exit(1)
    try:
        retired = generated.retire(config, args.user, args.name)
    except generated.GeneratedCredentialError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    if not retired:
        print(f"Error: no credential named {args.name}", file=sys.stderr)
        sys.exit(1)
    print(f"Retired credential: {args.name}")


def _alias_config(args):
    """The config, or an error exit where no mail could reach an alias."""
    from istota.mail import aliases

    config = load_config(Path(args.config) if args.config else None)
    try:
        aliases.require_catchall(config)
    except aliases.AliasRefused as refused:
        _alias_fail(refused)
    return config


def _alias_fail(problem) -> NoReturn:
    print(f"Error: {problem}", file=sys.stderr)
    sys.exit(1)


def _alias_user(config, name: str | None, hint: str) -> str:
    """The user an option named, or the only one there is."""
    if name is not None:
        return _configured_user_or_exit(config, name)
    if len(config.users) != 1:
        _alias_fail(f"which user? Pass {hint}")
    return next(iter(config.users))


def _alias_at(conn, address: str):
    from istota.mail import aliases

    alias = aliases.get_alias_by_address(conn, address)
    if alias is None:
        _alias_fail(f"there is no alias {address!r}")
    return alias


def cmd_alias_new(args):
    """Make an alias and print its address."""
    from istota.mail import aliases

    config = _alias_config(args)
    user_id = _alias_user(config, args.user, "--user")
    try:
        with db.get_db(config.db_path) as conn:
            alias = aliases.mint_alias(
                conn, config, user_id, args.service, purpose=args.purpose, label=args.label,
            )
    except aliases.AliasRefused as refused:
        _alias_fail(refused)
    print(alias.alias)


#: Sender domains a line of the list names; `show` has them all.
_ALIAS_DOMAINS_LISTED = 5


def cmd_alias_list(args):
    """One user's aliases, or everybody's."""
    from istota.lib.visible_text import visible_line
    from istota.mail import aliases

    config = _alias_config(args)
    user_id = None if args.all else _alias_user(config, args.user, "--user or --all")
    with db.get_db(config.db_path) as conn:
        owners = aliases.alias_owners(conn) if user_id is None else [user_id]
        found = [(aliases.list_aliases(conn, owner), aliases.sender_domains(conn, owner))
                 for owner in owners]
    if not any(rows for rows, _ in found):
        print("No aliases.")
    for rows, domains in found:
        for a in rows:
            names = domains.get(a.id, [])
            more = len(names) - _ALIAS_DOMAINS_LISTED
            listed = ", ".join(names[:_ALIAS_DOMAINS_LISTED]) + (f" and {more} more" if more > 0 else "")
            print(visible_line(
                f"{a.alias}  {f'{a.user_id}  ' if args.all else ''}{a.service}  {a.purpose}  {a.status}  "
                f"{a.received_count} received  last {a.last_received_at or 'never'}  "
                f"from {listed or 'nobody'}{f'  ({a.label})' if a.label else ''}"
            ))


def cmd_alias_show(args):
    from istota.lib.visible_text import visible_line
    from istota.mail import aliases

    config = _alias_config(args)
    with db.get_db(config.db_path) as conn:
        a = _alias_at(conn, args.alias)
        domains = aliases.sender_domains(conn, a.user_id).get(a.id, [])
        sent_count, sent = aliases.list_sent(conn, a)
    for name, value in (
        ("alias", a.alias), ("user", a.user_id), ("service", a.service), ("label", a.label),
        ("purpose", a.purpose), ("status", a.status), ("created", a.created_at),
        ("revoked", a.revoked_at), ("received", a.received_count),
        ("last received", a.last_received_at),
    ):
        if value is not None:
            print(visible_line(f"{name}: {value}"))
    print("sender domains:" if domains else "sender domains: none")
    for domain in domains:
        print(visible_line(f"  {domain}"))
    print(f"sent as it: {sent_count or 'none'}")
    for row in sent:
        print(visible_line(f"  {row['sent_at']} UTC  to {row['to_addr'] or 'unknown'}  {row['subject'] or ''}"))
    if sent_count > len(sent):
        print(f"  and {sent_count - len(sent)} earlier")


def cmd_alias_reply(args):
    """Answer a filed mail as its alias, under its owner's approval policy."""
    from dataclasses import replace

    from istota.mail import aliases, send as mail_send
    from istota.mail.support import get_email_config

    config = _alias_config(args)
    body = args.body if args.body is not None else Path(args.body_file).read_text()
    if not body.strip():
        _alias_fail("the reply has no text")
    try:
        with db.get_db(config.db_path) as conn:
            user_id = aliases.message_owner(conn, args.message)
            alias, mail = aliases.reply_to(conn, config, user_id or "", args.message, body=body)
        result = mail_send.deliver(
            config, user_id=alias.user_id, mail=mail, origin="user", limited=False,
            sender=replace(mail_send.bot_sender(get_email_config(config)), from_addr=alias.alias),
        )
    except aliases.AliasRefused as refused:
        _alias_fail(refused)
    except (OSError, smtplib.SMTPException) as e:
        _alias_fail(f"the mail could not be sent: {e}")
    if isinstance(result, mail_send.Refused):
        _alias_fail(f"nothing was sent: {result.message}")
    if isinstance(result, mail_send.Held):
        print(f"Held as draft {result.draft_id} for {alias.user_id} to approve.")
        print("STATE: held")
        return
    with db.get_db(config.db_path) as conn:
        db.record_sent_email(
            conn, user_id=alias.user_id, message_id=result.message_id, to_addr=", ".join(mail.to),
            subject=mail.subject, in_reply_to=mail.in_reply_to, references=mail.references,
        )
    print(f"Sent from {alias.alias} to {', '.join(mail.to)}.")
    print("STATE: sent")


def cmd_alias_revoke(args):
    from istota.mail import aliases

    config = _alias_config(args)
    try:
        with db.get_db(config.db_path) as conn:
            alias = _alias_at(conn, args.alias)
            changed = aliases.revoke_alias(conn, alias.user_id, alias.id)
    except aliases.AliasRefused as refused:
        _alias_fail(refused)
    print(f"{alias.alias} is turned off. Mail to it is dropped.")
    print(f"STATE: {'revoked' if changed else 'noop'}")


def cmd_alias_restore(args):
    from istota.mail import aliases

    config = _alias_config(args)
    try:
        with db.get_db(config.db_path) as conn:
            alias = _alias_at(conn, args.alias)
            changed = aliases.restore_alias(conn, config, alias.user_id, alias.id)
    except aliases.AliasRefused as refused:
        _alias_fail(refused)
    print(f"{alias.alias} takes mail.")
    print(f"STATE: {'restored' if changed else 'noop'}")


def cmd_alias_inbox(args):
    """The mail filed under one alias, for a person to read."""
    from istota.lib.visible_text import visible_line, visible_text
    from istota.mail import aliases

    config = _alias_config(args)
    with db.get_db(config.db_path) as conn:
        alias = _alias_at(conn, args.alias)
        messages = aliases.list_messages(conn, alias.user_id, alias.id, limit=args.limit)
    if not messages:
        print("No messages.")
    for m in messages:
        print(visible_line(f"[{m.id}] {m.received_at} UTC  {m.sender_email}"))
        print(visible_line(f"Subject: {m.subject or ''}"))
        print()
        if m.body_blanked_at is not None:
            print("(The text was removed when its retention ended.)")
        else:
            print(visible_text((m.body or "").replace("\r\n", "\n")))
        print()


def cmd_email(args):
    """Email management commands."""
    from istota.mail.support import get_email_config
    from .skills.email import list_emails
    from .transport.email import poll_emails
    config = load_config(Path(args.config) if args.config else None)

    if args.action == "poll":
        if not config.email.enabled:
            print("Email is not enabled in config", file=sys.stderr)
            sys.exit(1)
        task_ids = poll_emails(config)
        if task_ids:
            print(f"Created {len(task_ids)} task(s): {task_ids}")
        else:
            print("No new emails to process")

    elif args.action == "list":
        if not config.email.enabled:
            print("Email is not enabled in config", file=sys.stderr)
            sys.exit(1)
        email_config = get_email_config(config)
        try:
            emails = list_emails(
                folder=config.email.poll_folder,
                limit=args.limit,
                config=email_config,
            )
            if not emails:
                print("No emails found")
                return
            for e in emails:
                read_marker = " " if e.is_read else "*"
                subject = e.subject[:50] + "..." if len(e.subject) > 50 else e.subject
                print(f"{read_marker} [{e.id:6}] {e.sender:30} {subject}")
        except Exception as e:
            print(f"Error listing emails: {e}", file=sys.stderr)
            sys.exit(1)

    elif args.action == "test":
        if not all([args.to, args.subject, args.body]):
            print("Error: --to, --subject, and --body required for test", file=sys.stderr)
            sys.exit(1)
        from istota.mail.send import OutboundMail, bot_sender, deliver

        try:
            # The operator's own test message, from the operator's shell.
            deliver(
                config, user_id="", sender=bot_sender(get_email_config(config)),
                mail=OutboundMail(to=(args.to,), subject=args.subject, body=args.body),
                origin="system", limited=False, system_caller="cli_email_test",
            )
            print(f"Email sent to {args.to}")
        except Exception as e:
            print(f"Error sending email: {e}", file=sys.stderr)
            sys.exit(1)

    elif args.action == "probe":
        from istota.mail import probe

        def say(stage: str) -> None:
            print(f"{probe.STAGE_LABELS[stage]}...", file=sys.stderr, flush=True)

        result = probe.run_probe(config, progress=say)
        if args.json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            for line in probe.result_lines(result):
                print(f"  {line}")
            print(f"RESULT: {'ok' if result['ok'] else 'failed'}")
        if not result["ok"]:
            sys.exit(1)


def _auth_policy(config):
    from istota.webui.auth import policy_from_config

    return policy_from_config(config)


def _auth_read_password(args, policy, *, email, user_id):
    import getpass
    from istota.webui.auth import password_policy_error

    if sys.stdin.isatty():
        password = getpass.getpass("New password: ")
        if getpass.getpass("Confirm password: ") != password:
            raise ValueError("Passwords do not match")
    elif args.password_stdin:
        # Bound the read, preserving spaces and removing only the line ending.
        password = sys.stdin.readline(1026).removesuffix("\n").removesuffix("\r")
    else:
        raise ValueError("Use --password-stdin when stdin is not a terminal")
    error = password_policy_error(password, policy, email=email, user_id=user_id)
    if error:
        raise ValueError(error)
    return password


def _auth_link_origin(config, print_link):
    from istota.webui.origin import external_origin

    hostname, scheme = external_origin(config)
    if not print_link and not config.email.enabled:
        raise ValueError("email is not configured; use --print-link")
    return f"{scheme}://{hostname}"


def _auth_issue_link(config, identity, purpose, print_link):
    from istota.webui import auth as web_auth
    from istota.webui import auth_mail as web_auth_mail

    origin = _auth_link_origin(config, print_link)
    options = {
        "enrol": (config.web.auth_enrol_ttl_hours, 3600, web_auth_mail.build_enrol_email),
        "reset": (config.web.auth_reset_ttl_hours, 3600, web_auth_mail.build_reset_email),
    }
    ttl, multiplier, builder = options[purpose]
    token = web_auth.issue_token(
        config.db_path, identity.user_id, purpose, ttl * multiplier, expected_identity=identity,
    )
    link = f"{origin}/istota/auth/set-password?token={token}"
    if print_link:
        print(link)
        return
    profile = user_profiles.get_profile(config.db_path, identity.user_id)
    subject, plain, html = builder(config.bot_name, profile.display_name if profile else "", link, ttl)
    if not web_auth_mail.send_auth_email(config, identity.email, subject, plain, html):
        raise ValueError("Auth email could not be sent; retry or use --print-link")


def cmd_web(args):
    """`istota web login-code`: a one-use login code for the Mac app.

    Prints the code alone, for the app to open `/istota/auth/local#<code>`
    within a minute. Minting needs a shell in the VM, which is what makes the
    code its owner's.
    """
    from istota.webui import auth as web_auth

    config = load_config(Path(args.config) if args.config else None)
    db_path = config.db_path
    try:
        if not config.web.has_method("local_code"):
            raise ValueError('[web] auth does not include "local_code"; this install takes no login codes')
        if not db_path.exists():
            raise ValueError("DB not found; run `istota init` first")
        user_id = args.user or web_auth.local_login_user(db_path)
        print(web_auth.issue_token(db_path, user_id, "local_login", web_auth.LOCAL_LOGIN_TTL_SECONDS))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    except sqlite3.Error:
        print("Error: Auth database operation failed", file=sys.stderr)
        sys.exit(1)


def cmd_egress(args):
    """What a user's scheduled work may reach: read and change their approvals.

    The operator's door beside the settings page, and the one place another user's
    approvals can be changed, since this is the host's terminal. Hostnames and job
    text are printed here for that operator.
    """
    from .notifications.resolvers import egress_refused
    from .rooms import egress, job_approval_links, site_rules

    config = load_config(Path(args.config) if args.config else None)
    if not config.db_path.exists():
        print("Error: DB not found; run `istota init` first", file=sys.stderr)
        sys.exit(1)
    with db.get_db(config.db_path) as conn:
        if args.egress_action == "list":
            subjects = [
                egress.describe_subject(
                    conn, args.user, subject,
                    ceiling=config.security.scheduled_job_max_unapproved,
                    broker=config.security.credential_broker.enabled,
                )
                for subject in egress.list_subject_names(conn, args.user)
            ]
            # Not a subject here: only an admin's decision in the web app grants one.
            chat_hosts = sorted(egress.approved_hosts(conn, args.user, egress.CHAT_SUBJECT))
            sites = [
                site for site in site_rules.list_rules(conn) if site["user_id"] in ("", args.user)
            ]
            if args.json:
                listed = {
                    "user": args.user, "subjects": subjects, "chat_hosts": chat_hosts, "sites": sites,
                }
                print(json.dumps(listed, indent=2))
                return
            if chat_hosts:
                print(f"{egress.CHAT_SUBJECT} approved {' '.join(chat_hosts)}")
            for site in sites:
                decided = "allowed" if site["rule"] == "allow" else "blocked"
                print(f"site {site['host']} {decided} for {site['user_id'] or 'everyone'}")
            for item in subjects:
                entries = [
                    *item["hosts"], *(f"skill:{name}" for name in item["skills"]),
                    *(f"credential:{name}" for name in item["credentials"]),
                ]
                state = f"{item['by_default']}-by-default" if item["by_default"] else item["state"]
                # A job's name comes from CRON.md, which a model can write.
                subject = egress.visible_line(item["subject"])
                print(f"{subject} {state} {' '.join(entries)}".rstrip())
                job = item["job"]
                if job and job["run_state"] != egress.JOB_RUNNING:
                    print(f"  {job['run_state']}")
                if job and job["waiting"]:
                    print(f"  waiting {' '.join(item['waiting_on']) or job['reach']}")
                if job:
                    # What `grant ... open|public|mail --digest` approves, spelled out (#985).
                    print(f"  digest {job['digest']}")
                    if job["hidden_characters"]:
                        print("  hidden characters, spelled out as \\u{...}")
                    for column in egress.SHOWN_COLUMNS:
                        if job[column] and not (
                            column == "send_mail" and job[column] == egress.SEND_MAIL_HELD
                        ):
                            print(f"  {column}:")
                            for line in job[column].split("\n"):
                                print(f"    {line}")
                    if job["publish_shared_kv_trusted"]:
                        print("  publish_shared_kv_trusted: true")
                    if job["mail_approved"]:
                        print("  mail approved")
                for refused in item["refused"]:
                    print(f"  refused {refused['entry']} hits={refused['hits']}")
                    if refused["dropped_approval"]:
                        print(
                            f"    approved {refused['dropped_approval']['approved_at']}, "
                            f"text changed {refused['dropped_approval']['text_changed_at']}"
                        )
            return
        conn.execute("BEGIN IMMEDIATE")
        if not egress.subject_exists(conn, args.user, args.subject):
            print(f"Error: {args.user} has no such subject", file=sys.stderr)
            sys.exit(1)
        try:
            if args.egress_action == "revoke":
                egress.remove_grant(conn, args.user, args.subject, args.entry)
            elif args.entry in egress.JOB_REQUESTS:
                if not args.digest:
                    raise egress.EntryRefused(
                        f"Pass --digest, as `istota egress list {args.user}` prints it "
                        "beside the text it approves.",
                    )
                egress.approve_job(
                    conn, args.user, args.subject, args.entry, args.digest, decided_via="cli",
                )
                print(json.dumps(egress.describe_subject(conn, args.user, args.subject)["job"], indent=2))
            else:
                if args.digest:
                    raise egress.EntryRefused("--digest pins only an open, public or mail approval.")
                skills = None
                if args.entry.startswith("skill:"):
                    from .skills._loader import load_skill_index

                    skills = load_skill_index(
                        config.skills_dir, bundled_dir=config.bundled_skills_dir,
                    )
                parsed = egress.parse_entry(args.entry)
                if parsed.kind in egress.JOB_REQUESTS:
                    raise egress.EntryRefused(
                        "Name the kind alone, `open`, `public` or `mail`, and pass --digest "
                        "to pin the text.",
                    )
                egress.add_grant(
                    conn, args.user, args.subject, parsed.text, decided_via="cli", skill_index=skills,
                    operator=egress.operator_endpoints(conn, config, args.user),
                )
                egress.clear_refused(conn, args.user, args.subject, parsed.text)
        except egress.StaleJob:
            print(
                "Error: This job's text no longer has that digest. "
                f"Read it again with `istota egress list {args.user}`.",
                file=sys.stderr,
            )
            sys.exit(1)
        except egress.EntryRefused as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)
        job_approval_links.revoke_for_subject(config, conn, args.user, args.subject)
        egress_refused.resolve_if_settled(conn, args.user, args.subject, by="cli")
        conn.commit()
    print("state=changed")


def cmd_auth(args):
    """Manage web identities separately from profiles and routing addresses."""
    from istota.webui import auth as web_auth

    config = load_config(Path(args.config) if args.config else None)
    db_path = config.db_path
    if not db_path.exists():
        print("Error: DB not found; run `istota init` first", file=sys.stderr)
        sys.exit(1)
    try:
        action = args.auth_action
        if action == "list":
            profiles = user_profiles.list_profiles(db_path)
            identities = {row.user_id: row for row in web_auth.list_identities(db_path)}
            for user_id in sorted(profiles.keys() | identities.keys()):
                identity = identities.get(user_id)
                if identity is None:
                    print(f"{user_id} nextcloud_only")
                    continue
                status = "orphaned" if user_id not in profiles else "live"
                print(f"{user_id} email={identity.email} password_set={bool(identity.password_hash)} "
                      f"disabled={identity.disabled} last_login={identity.last_login_at or '-'} {status}")
            print("state=unchanged")
            return

        user_id = args.user_id
        identity = web_auth.get_identity(db_path, user_id)
        # The admin page's rule; --force leaves it out.
        admins = None if getattr(args, "force", False) else set(config.admin_users)
        state = "updated"
        if action == "add":
            email = web_auth.normalize_email(args.email)
            if not email:
                raise ValueError("Email must not be empty")
            profiles = user_profiles.list_profiles(db_path)
            from .lib.user_ids import user_id_index
            user_id_index([*config.users, *profiles, user_id])
            if user_id not in profiles:
                if not args.create_user:
                    raise ValueError("No user profile; use `istota user ensure` or --create-user")
                if not web_auth.valid_new_user_id(user_id):
                    raise ValueError("New user id must match [a-z0-9][a-z0-9._-]{0,31}")
                refusal = user_id_refusal(config.email, user_id)
                if refusal and user_id not in config.users:
                    raise ValueError(refusal)
            owner = web_auth.get_identity_by_email(db_path, email)
            if owner and owner.user_id != user_id:
                raise ValueError(f"That address is already a login for {owner.user_id}")
            # Before `ensure_profile` below, so a refused --create-user leaves
            # no profile behind; `upsert_identity` repeats it under its lock.
            if identity is None or identity.email != web_auth.normalize_email(email):
                with db.get_db(db_path) as conn:
                    holder = user_profiles.find_identity_conflicts(
                        conn, user_id, email_addresses=[web_auth.normalize_email(email)],
                    )
                if holder:
                    raise ValueError(
                        f"That address is already an email address of {next(iter(holder.values()))}"
                    )
            wants_link = args.send_invite or args.print_link
            if wants_link:
                _auth_link_origin(config, args.print_link)
                if identity and identity.disabled:
                    raise ValueError("Identity is disabled")
            password = None
            if args.password_stdin:
                password = _auth_read_password(args, _auth_policy(config), email=email, user_id=user_id)
            if user_id not in profiles:
                user_profiles.ensure_profile(db_path, user_id)
            previous = identity
            identity = web_auth.upsert_identity(
                db_path, user_id, email, reject_address_holders=True,
            )
            if previous is None:
                state = "created"
            elif previous == identity and password is None and not wants_link:
                state = "unchanged"
            if previous is not None and previous.email != identity.email:
                from .webui import auth_mail

                profile = user_profiles.get_profile(db_path, user_id)
                sent = auth_mail.notify_address_changed(
                    config, previous.email, profile.display_name if profile else "",
                    changed_by="the operator, on the server",
                )
                if not sent and auth_mail.can_send(config):
                    print("warning: the old address could not be mailed about the change", file=sys.stderr)
            if password is not None:
                web_auth.set_password(db_path, user_id, password)
            if wants_link:
                _auth_issue_link(config, identity, "enrol", args.print_link)
        elif action == "remove":
            # The guard refuses a user with no identity, where this is "unchanged".
            guarded = admins if identity is not None else None
            state = "updated" if web_auth.delete_identity(
                db_path, user_id, protected_admins=guarded,
            ) else "unchanged"
        elif action == "logout-all":
            web_auth.bump_epoch(db_path, user_id)
        else:
            if identity is None:
                raise ValueError("No email identity for this user; use `istota auth add` first")
            if action == "set-password":
                password = _auth_read_password(args, _auth_policy(config), email=identity.email, user_id=user_id)
                web_auth.set_password(db_path, user_id, password)
            elif action in ("invite", "reset"):
                purpose = {"invite": "enrol", "reset": "reset"}[action]
                _auth_issue_link(config, identity, purpose, args.print_link)
            elif action == "sign-in-code":
                # Recovery when mail is down. The code works only in the browser
                # that opened the request, and anyone can open one for an address,
                # so the operator confirms the request time with the user first.
                minted = web_auth.mint_sign_in_code(db_path, user_id)
                print(f"code={minted.code} requested_at={minted.requested_at} UTC "
                      f"expires_at={minted.expires_at} UTC pending={minted.pending}")
                if minted.pending > 1:
                    print(f"warning: {minted.pending} pending sign-ins for this address; the code is for the newest. "
                          "Confirm the request time with the user before reading it out.", file=sys.stderr)
            elif action == "step-up-code":
                waiting, minted = web_auth.mint_step_up_code(db_path, user_id)
                print(f"code={minted.code} action={waiting} requested_at={minted.requested_at} UTC "
                      f"expires_at={minted.expires_at} UTC")
            elif action in ("disable", "enable"):
                web_auth.set_disabled(db_path, user_id, action == "disable", protected_admins=admins)
        print(f"state={state}")
    except web_auth.LastAdminError as exc:
        print(f"Error: {exc}. Use --force to do it anyway.", file=sys.stderr)
        sys.exit(1)
    except (ValueError, EOFError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    except sqlite3.IntegrityError:
        owner = web_auth.get_identity_by_email(db_path, args.email) if action == "add" else None
        message = f"That address is already a login for {owner.user_id}" if owner else "Auth database constraint failed"
        print(f"Error: {message}", file=sys.stderr)
        sys.exit(1)
    except sqlite3.Error:
        print("Error: Auth database operation failed", file=sys.stderr)
        sys.exit(1)


def cmd_user_list(args):
    """List configured users."""
    config = load_config(Path(args.config) if args.config else None)

    if not config.users:
        print("No users configured")
        return
    for user_id, user_config in config.users.items():
        emails = ", ".join(user_config.email_addresses) if user_config.email_addresses else "(none)"
        sms_number = user_profiles.mask_sms_phone_number(
            getattr(user_config, "sms_phone_number", "")
        ) or "(none)"
        print(f"{user_id:15} {user_config.display_name:20} {emails} {sms_number}")


def cmd_user_lookup(args):
    """Look up a user by email."""
    config = load_config(Path(args.config) if args.config else None)

    if not args.email:
        print("Error: --email required for lookup", file=sys.stderr)
        sys.exit(1)
    user_id = config.find_user_by_email(args.email)
    if user_id:
        user_config = config.get_user(user_id)
        print(f"User ID: {user_id}")
        print(f"Display name: {user_config.display_name}")
        print(f"Email addresses: {', '.join(user_config.email_addresses)}")
    else:
        print(f"No user found for email: {args.email}")


def cmd_user_init(args):
    """Initialize bot-managed directories for a user."""
    config = load_config(Path(args.config) if args.config else None)

    user_id = args.username

    # Warn if user not in config but proceed anyway
    if user_id not in config.users:
        print(f"Warning: User '{user_id}' not found in config, but proceeding anyway")

    print(f"Initializing directories for user '{user_id}'...")
    if config.has_workspace:
        print(f"Workspace: {config.workspace_path}")
    else:
        print("Workspace: none configured")
    print(f"Base path: {get_user_base_path(user_id)}")

    success = ensure_user_directories_v2(config, user_id)
    if success:
        print(f"Directories created: inbox/, memories/, {config.bot_dir_name}/, shared/, scripts/")
    else:
        print("Warning: Some directories may not have been created", file=sys.stderr)

    if args.init_memory:
        print("Initializing memory file...")
        if init_user_memory_v2(config, user_id):
            print(f"Memory file created: {config.bot_dir_name}/config/USER.md")
        else:
            print("Error: Failed to create memory file", file=sys.stderr)
            sys.exit(1)


def cmd_user_status(args):
    """Show status of user's bot-managed directories."""
    config = load_config(Path(args.config) if args.config else None)

    user_id = args.username

    print(f"User: {user_id}")
    if config.has_workspace:
        print(f"Workspace: {config.workspace_path}")
    else:
        print("Workspace: none configured")
    print(f"Base path: {get_user_base_path(user_id)}")
    print()

    # Check if user is in config
    if user_id in config.users:
        user_config = config.get_user(user_id)
        print(f"Config: Found (display_name: {user_config.display_name})")
    else:
        print("Config: Not found in config")
    print()

    # Check directories
    print("Directories:")
    dir_status = user_directories_exist_v2(config, user_id)
    for subdir, exists in dir_status.items():
        status = "exists" if exists else "missing"
        print(f"  {subdir}/: {status}")
    print()

    # Check memory file
    print("Memory file:")
    line_count = get_memory_line_count_v2(config, user_id)
    if line_count is not None:
        print(f"  Status: initialized ({line_count} lines)")
    else:
        print("  Status: not initialized")


def _whatsapp_binding_for_display(db_path, user_id):
    """The user's WhatsApp binding, or `None` on a database without the table.

    `user ensure` and `user show` read this on *every* invocation, whatever
    flags were passed, so a database whose `init_db` has not run yet — a
    deploy or a `git pull` that lands the code before the migration — would
    otherwise traceback out of a command that had already written the profile
    row. `user_profiles._row_get` takes the same posture one level down for
    the same window: an absent column reads as its default rather than as a
    crash.
    """
    try:
        with db.get_db(db_path) as conn:
            return db.get_whatsapp_binding(conn, user_id)
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        return None


def _permissions_for_display(db_path, user_id):
    """The user's permission rows, or none before `istota init` made the table."""
    try:
        with db.get_db(db_path) as conn:
            return permissions.held(conn, "user", user_id)
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        return []


# Compatibility for callers that compare ensure's enrollment state.
_whatsapp_binding_state = user_profiles.whatsapp_binding_state


def user_ensure_updates(args):
    """Normalize supplied ensure flags into a partial profile update."""
    # Build the partial-update dict from flags the user actually passed.
    updates: dict[str, object] = {}
    if args.display_name is not None:
        updates["display_name"] = args.display_name
    if getattr(args, "full_name", None) is not None:
        updates["full_name"] = args.full_name
    if args.tz is not None:
        updates["timezone"] = args.tz
    language = getattr(args, "language", None)
    if language is not None:
        updates["language"] = language
    document_language = getattr(args, "document_language", None)
    if document_language is not None:
        updates["document_languages"] = [tag for tag in document_language if tag]
    if args.email is not None:
        updates["email_addresses"] = list(args.email)
    sms_number = getattr(args, "sms_number", None)
    clear_sms_number = bool(getattr(args, "clear_sms_number", False))
    if sms_number is not None:
        updates["sms_phone_number"] = user_profiles.normalize_sms_phone_number(sms_number)
    elif clear_sms_number:
        updates["sms_phone_number"] = ""
    if args.trusted_sender is not None:
        updates["trusted_email_senders"] = list(args.trusted_sender)
    if args.quiet_sender is not None:
        updates["quiet_email_senders"] = list(args.quiet_sender)
    if args.log_channel is not None:
        updates["log_channel"] = args.log_channel
    if args.alerts_channel is not None:
        updates["alerts_channel"] = args.alerts_channel
    if args.max_foreground_workers is not None:
        updates["max_foreground_workers"] = args.max_foreground_workers
    if args.max_background_workers is not None:
        updates["max_background_workers"] = args.max_background_workers
    if args.disabled_skill is not None:
        updates["disabled_skills"] = list(args.disabled_skill)
    if args.disabled_module is not None:
        updates["disabled_modules"] = [name for name in args.disabled_module if name]
    correspondent_scope = getattr(args, "correspondent_scope", None)
    if correspondent_scope is not None:
        updates["correspondent_scopes"] = list(correspondent_scope)
    elif getattr(args, "clear_correspondent_scopes", False):
        updates["correspondent_scopes"] = []
    if args.default_destination is not None:
        updates["default_destination"] = args.default_destination or "talk"
    if args.default_room is not None:
        updates["default_room"] = args.default_room.strip()
    if args.route is not None:
        routing: dict[str, str] = {}
        for entry in args.route:
            purpose, sep, descriptor = entry.partition("=")
            purpose = purpose.strip()
            descriptor = descriptor.strip()
            if not sep or not purpose:
                raise ValueError("--route expects purpose=descriptor")
            user_profiles.validate_provisioning_route(purpose, descriptor)
            if descriptor:
                routing[purpose] = descriptor
        updates["routing"] = routing
    if getattr(args, "outbound_approval", None) is not None:
        updates["outbound_approval"] = args.outbound_approval
    for name in ("answer_unknown_senders", "correspondent_user_md"):
        if getattr(args, name, None) is not None:
            updates[name] = getattr(args, name)
    if getattr(args, "mail_model", None) is not None:
        updates["mail_model"] = args.mail_model
    for name in ("answers_to", "answers_to_room", "send_from_own_address"):
        if getattr(args, name, None) is not None:
            updates[name] = getattr(args, name)
    if getattr(args, "external_turn_display", None) is not None:
        updates["external_turn_display"] = args.external_turn_display
    if getattr(args, "default_briefings", None) is not None:
        raise ValueError("default_briefings is migration input only; use All users delivery preferences")
    if getattr(args, "briefing_email_html", None) is not None:
        updates["briefing_email_html"] = args.briefing_email_html
    if getattr(args, "timezone_follow_location", None) is not None:
        updates["timezone_follow_location"] = args.timezone_follow_location

    return updates


def cmd_user_ensure(args):
    """Create or update a user_profiles row (idempotent).

    Drop-in replacement for templating per-user TOML files via Ansible.
    Only the flags the operator passes are written; omitted flags leave
    the existing column value untouched (or use defaults on first insert).

    ``--managed`` also records the fields this call asserted, which the web
    then refuses to edit; ``--seed`` writes only into a new row or an empty
    identity and releases every lock. Neither leaves the managed set alone, so
    a hand-run ensure neither locks nor unlocks anything.
    """
    from . import user_profiles

    config = load_config(Path(args.config) if args.config else None)
    user_id = args.name
    db_path = config.db_path

    canonical = config.resolve_user_id(user_id)
    if canonical is not None and canonical != user_id:
        print(f"Error: User ID differs only in case from {canonical!r}", file=sys.stderr)
        sys.exit(1)
    refusal = user_id_refusal(config.email, user_id) if canonical is None else None
    if refusal:
        print(f"Error: {refusal}", file=sys.stderr)
        sys.exit(1)

    if not Path(db_path).exists():
        print(f"Error: DB not found at {db_path}; run `istota init` first", file=sys.stderr)
        sys.exit(1)

    try:
        updates = user_ensure_updates(args)
        if updates.get("mail_model"):
            from istota.mail.correspondence import mail_model_selection

            stored = user_profiles.get_profile(db_path, user_id)
            if stored is None or stored.mail_model != updates["mail_model"].strip():
                updates["mail_model"] = mail_model_selection(config, updates["mail_model"], is_admin=True)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    whatsapp_number = getattr(args, "whatsapp_number", None)
    whatsapp_bsuid = getattr(args, "whatsapp_bsuid", None)
    clear_whatsapp = bool(getattr(args, "clear_whatsapp", False))
    reset_whatsapp = bool(getattr(args, "reset_whatsapp_identity", False))

    wanted = {name: True for name in getattr(args, "grant", None) or ()}
    for name in getattr(args, "revoke", None) or ():
        if name in wanted:
            print(f"Error: --grant {name} and --revoke {name} cannot be combined", file=sys.stderr)
            sys.exit(2)
        wanted[name] = False

    managed_mode = bool(getattr(args, "managed", False))
    seed_mode = bool(getattr(args, "seed", False))
    if managed_mode and seed_mode:
        # The parser refuses the pair; this is for a caller building `args`.
        print("Error: --managed and --seed cannot be combined", file=sys.stderr)
        sys.exit(2)
    if seed_mode and wanted:
        # A seed runs on every converge and must not undo what an admin chose since.
        print("Error: --seed cannot be combined with --grant or --revoke", file=sys.stderr)
        sys.exit(2)

    if clear_whatsapp:
        whatsapp_op = "clear"
    elif reset_whatsapp:
        whatsapp_op = "reset"
    elif whatsapp_number is not None or whatsapp_bsuid is not None:
        whatsapp_op = "set"
    else:
        whatsapp_op = None
    try:
        result = user_profiles.provision_user(
            db_path, user_id, updates,
            mode="managed" if managed_mode else "seed" if seed_mode else "update",
            whatsapp_op=whatsapp_op, whatsapp_number=whatsapp_number,
            whatsapp_bsuid=whatsapp_bsuid, config=config,
        )
    except user_profiles.ProvisioningRefused as refused:
        for line in refused.lines:
            print(f"Error: {line}", file=sys.stderr)
        sys.exit(1)
    profile, binding, state = result.profile, result.binding, result.state
    seed_kept = result.seed_kept
    confirmed = None
    if getattr(args, "confirm_whatsapp_number", False):
        from istota.transport.whatsapp import holds

        with db.get_db(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            held = binding is not None and binding.held_at is not None
            confirmed = holds.release(conn, user_id, by="admin")
            binding = db.get_whatsapp_binding(conn, user_id)
        if confirmed and state == "noop":
            state = "updated"
        if held and not confirmed:
            print(
                "Error: the WhatsApp account that wrote belongs to another user's "
                "binding; clear that one first", file=sys.stderr,
            )
            sys.exit(1)

    if wanted:
        from istota.groups import rooms as group_rooms

        with db.get_db(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            change = permissions.set_for_user(conn, config, user_id, wanted, by="cli")
        group_rooms.signal_stopped_tasks(change.pids)
        if change.changed and state == "noop":
            state = "updated"

    print(f"User {user_id!r} ensured.")
    if confirmed is not None:
        print("  whatsapp: " + ("hold ended" if confirmed else "was not on hold"))
    print(f"  display_name: {profile.display_name}")
    if profile.full_name:
        print(f"  full_name: {profile.full_name}")
    print(f"  timezone:     {profile.timezone or '(not set; UTC)'}")
    if profile.email_addresses:
        print(f"  emails:       {', '.join(profile.email_addresses)}")
    if profile.sms_phone_number:
        print(
            "  sms_number:   "
            + user_profiles.mask_sms_phone_number(profile.sms_phone_number)
        )
    if seed_kept:
        print(f"  seed: kept the stored value of {', '.join(sorted(seed_kept))}")

    # What a user's vault selection *is* now is a filename out of their own
    # `{bot_dir}/vault/` folder, held in the reserved `_vault_file` KV
    # namespace. Only the *clear* is here: choosing a file from the CLI would be
    # a second way to say what the settings card already says, against a listing
    # this process would have to read off a FUSE mount. Taking the stored name
    # away is the operator's route back to the resolver's own rules — the only
    # file in the folder, or a question when there are several.

    if binding is not None:
        # Masked, always. `istota user show` is the private operator surface
        # that returns these in full.
        if binding.bootstrap_phone_number:
            print(
                "  whatsapp_number: "
                + user_profiles.mask_phone_number(binding.bootstrap_phone_number)
            )
        if binding.bsuid:
            print(
                "  whatsapp_bsuid: "
                + user_profiles.mask_whatsapp_identifier(binding.bsuid)
            )
        if binding.jid:
            # Masked for a stronger reason than the BSUID is: a JID embeds the
            # subscriber's phone number in plain digits, so printing it raw
            # would put on this surface exactly what the line above it
            # deliberately masks.
            print(
                "  whatsapp_jid: "
                + user_profiles.mask_whatsapp_identifier(binding.jid)
            )
        if binding.held_at:
            print(f"  whatsapp_hold: since {binding.held_at} UTC, until the number is confirmed")
        if binding.opted_out_at:
            print("  whatsapp: opted out")
    if held := _permissions_for_display(db_path, user_id):
        print(f"  permissions: {', '.join(held)}")
    if profile.log_channel:
        print(f"  log_channel:  {profile.log_channel}")
    if profile.alerts_channel:
        print(f"  alerts_channel: {profile.alerts_channel}")
    if profile.trusted_email_senders:
        print(f"  trusted_senders: {', '.join(profile.trusted_email_senders)}")
    if profile.quiet_email_senders:
        print(f"  quiet_senders: {', '.join(profile.quiet_email_senders)}")
    if profile.disabled_modules:
        print(f"  disabled_modules: {', '.join(profile.disabled_modules)}")
    if profile.correspondent_scopes:
        print(f"  correspondent_scopes: {', '.join(profile.correspondent_scopes)}")
    if profile.language:
        print(f"  language: {profile.language}")
    if profile.document_languages:
        print(f"  document_languages: {', '.join(profile.document_languages)}")
    if profile.default_destination and profile.default_destination != "talk":
        print(f"  default_destination: {profile.default_destination}")
    if profile.default_room:
        print(f"  default_room: {profile.default_room}")
    if profile.outbound_approval:
        print(f"  outbound_approval: {profile.outbound_approval}")
    if profile.answer_unknown_senders:
        print(f"  answer_unknown_senders: {profile.answer_unknown_senders}")
    if profile.correspondent_user_md:
        print(f"  correspondent_user_md: {profile.correspondent_user_md}")
    if profile.mail_model:
        print(f"  mail_model: {profile.mail_model}")
    if profile.answers_to:
        print(f"  answers_to: {profile.answers_to}")
    if profile.answers_to_room:
        print(f"  answers_to_room: {profile.answers_to_room}")
    if profile.send_from_own_address:
        print("  send_from_own_address: on")
    if profile.external_turn_display and profile.external_turn_display != "collapsed":
        print(f"  external_turn_display: {profile.external_turn_display}")
    if not profile.default_briefings:
        print("  default_briefings: off")
    if not profile.briefing_email_html:
        print("  briefing_email_html: off")
    if profile.timezone_follow_location:
        print("  timezone_follow_location: on")
    if profile.routing:
        print(f"  routing: {', '.join(f'{k}={v}' for k, v in sorted(profile.routing.items()))}")
    print(f"STATE: {state}")


def cmd_user_show(args):
    """Show the stored profile for a user (DB row only — no TOML overlay)."""
    from . import user_profiles

    config = load_config(Path(args.config) if args.config else None)
    db_path = config.db_path
    if not Path(db_path).exists():
        print(f"Error: DB not found at {db_path}", file=sys.stderr)
        sys.exit(1)

    profile = user_profiles.get_profile(db_path, args.name)
    if profile is None:
        print(f"No DB profile row for {args.name!r}")
        return

    binding = _whatsapp_binding_for_display(db_path, args.name)
    print(json.dumps({
        "user_id": profile.user_id,
        "display_name": profile.display_name,
        "full_name": profile.full_name,
        "email_addresses": profile.email_addresses,
        "sms_phone_number": profile.sms_phone_number,
        # Complete, not masked: this command already returns the full
        # `sms_phone_number` and exists for private operator automation. Every
        # general surface masks these instead.
        "whatsapp": None if binding is None else {
            "bootstrap_phone_number": binding.bootstrap_phone_number,
            "bsuid": binding.bsuid,
            "jid": binding.jid,
            "provider": binding.provider,
            "send_id": binding.send_id,
            "username": binding.username,
            "opted_out_at": binding.opted_out_at,
            "held_at": binding.held_at,
            "last_user_message_at": binding.last_user_message_at,
            "enrolled_at": binding.enrolled_at,
            "last_seen_at": binding.last_seen_at,
        },
        "timezone": profile.timezone,
        "language": profile.language,
        "document_languages": profile.document_languages,
        "log_channel": profile.log_channel,
        "alerts_channel": profile.alerts_channel,
        "max_foreground_workers": profile.max_foreground_workers,
        "max_background_workers": profile.max_background_workers,
        "disabled_skills": profile.disabled_skills,
        "disabled_modules": profile.disabled_modules,
        "permissions": _permissions_for_display(db_path, args.name),
        "correspondent_scopes": profile.correspondent_scopes,
        "trusted_email_senders": profile.trusted_email_senders,
        "quiet_email_senders": profile.quiet_email_senders,
        "routing": profile.routing,
        "default_destination": profile.default_destination,
        "default_room": profile.default_room,
        "outbound_approval": profile.outbound_approval,
        "answer_unknown_senders": profile.answer_unknown_senders,
        "correspondent_user_md": profile.correspondent_user_md,
        "mail_model": profile.mail_model,
        "answers_to": profile.answers_to,
        "answers_to_room": profile.answers_to_room,
        "send_from_own_address": profile.send_from_own_address,
        "external_turn_display": profile.external_turn_display,
        "default_briefings": profile.default_briefings,
        "briefing_email_html": profile.briefing_email_html,
        "timezone_follow_location": profile.timezone_follow_location,
    }, indent=2))


def cmd_user_remove(args):
    """Remove a user and archive what was theirs (`maintenance.removal_archive`)."""
    from .maintenance import removal_archive

    config = load_config(Path(args.config) if args.config else None)
    try:
        report = removal_archive.remove_user(config, args.name)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    if not report.found:
        print(f"Error: no user {args.name!r}, and nothing to remove under that id; "
              "`istota user list` shows the ids.", file=sys.stderr)
        for line in report.problems:
            print(f"Not checked: {line}", file=sys.stderr)
        for line in report.kept:
            print(f"Kept {line}", file=sys.stderr)
        sys.exit(1)
    if report.profile_removed:
        print(f"Removed profile row for {args.name!r}.")
    else:
        print(f"No profile row for {args.name!r}; removed anything else left under that id.")
    for line in report.done:
        print(f"Archived {line}")
    for line in report.deleted:
        print(f"Deleted {line}")
    for line in report.kept:
        print(f"Kept {line}")
    print(f"Archive: {report.archive}")
    if report.problems:
        for line in report.problems:
            print(f"Not finished: {line}", file=sys.stderr)
        print("Run the same command again to finish; it resumes this archive.", file=sys.stderr)
        sys.exit(2)


#: `created_by` / `added_by` / `ended_by` for a write made through this CLI.
#: Provenance only, never an authorization input: the operator CLI is already
#: privileged, and it has no task identity to record.
_GROUP_OPERATOR = "operator"


def _group_fail(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(1)


def _group_config(args):
    return load_config(Path(args.config) if args.config else None)


def cmd_group_create(args):
    from .groups import service

    config = _group_config(args)
    with db.get_db(config.db_path) as conn:
        try:
            result = service.create_group(
                conn, config, args.group_id, kind=args.kind or "group",
                display_name=args.name or args.group_id,
                owners=getattr(args, "owners", []), actor_id=_GROUP_OPERATOR,
                is_operator=True, expected_revision=0,
            )
        except ValueError as exc:
            _group_fail(str(exc))
    print(json.dumps(result, indent=2))
    if not result["storage_available"]:
        print("Storage unavailable. The group was created; retry directory seeding with group ensure-storage.")


def cmd_group_ensure_storage(args):
    from .storage import ensure_group_directories

    config = _group_config(args)
    with db.get_db(config.db_path) as conn:
        group = db.get_group(conn, args.group_id)
        if group is None:
            _group_fail("Group not found")
    available = ensure_group_directories(config, args.group_id, display_name=group["display_name"])
    print(json.dumps({"group_id": args.group_id, "storage_available": available}))


def cmd_group_update(args):
    from .groups import service

    config = _group_config(args)
    with db.get_db(config.db_path) as conn:
        try:
            result = service.update_group(
                conn, args.group_id, actor_id=_GROUP_OPERATOR, is_operator=True,
                expected_revision=args.revision, display_name=args.name, kind=args.kind,
            )
        except ValueError as exc:
            _group_fail(str(exc))
    print(json.dumps(result, indent=2))


def cmd_group_list(args):
    config = _group_config(args)
    with db.get_db(config.db_path) as conn:
        groups = db.list_groups(conn, include_archived=args.all)
        members = {g["group_id"]: db.list_group_members(conn, g["group_id"])
                   for g in groups}
    if not groups:
        print("No groups")
        return
    for g in groups:
        state = " (archived)" if g["archived_at"] else ""
        print(f"{g['group_id']:20} {g['kind']:10} {g['display_name']:24} "
              f"{len(members[g['group_id']])} member(s){state}")


def cmd_group_show(args):
    """The group, its current members and its whole membership history."""
    config = _group_config(args)
    with db.get_db(config.db_path) as conn:
        group = db.get_group(conn, args.group_id, include_archived=True)
        if group is None:
            _group_fail(f"no such group: {args.group_id!r}")
        group["members"] = db.list_group_members(conn, args.group_id)
        group["history"] = db.group_membership_history(conn, args.group_id)
        group["events"] = [dict(row) for row in conn.execute(
            "SELECT * FROM group_events WHERE group_id = ? ORDER BY id", (args.group_id,),
        )]
    print(json.dumps(group, indent=2))


def cmd_group_add_member(args):
    from .groups import service

    config = _group_config(args)
    with db.get_db(config.db_path) as conn:
        try:
            result = service.change_membership(
                conn, config, args.group_id, args.user_id, role=args.role,
                actor_id=_GROUP_OPERATOR, is_operator=True,
                expected_revision=args.revision,
                acknowledge_history=getattr(args, "acknowledge_history", False),
                replacement_owner=getattr(args, "replacement_owner", None),
            )
        except ValueError as exc:
            _group_fail(str(exc))
    print(json.dumps(result, indent=2))


def cmd_group_remove_member(args):
    from .groups import service

    config = _group_config(args)
    with db.get_db(config.db_path) as conn:
        try:
            result = service.change_membership(
                conn, config, args.group_id, args.user_id, role=None,
                actor_id=_GROUP_OPERATOR, is_operator=True, expected_revision=args.revision,
                replacement_owner=getattr(args, "replacement_owner", None),
            )
        except ValueError as exc:
            _group_fail(str(exc))
        result["history"] = db.group_membership_history(conn, args.group_id)
    print(json.dumps(result, indent=2))


def cmd_group_archive(args):
    from .groups import service

    config = _group_config(args)
    with db.get_db(config.db_path) as conn:
        try:
            result = service.archive_group(
                conn, args.group_id, actor_id=_GROUP_OPERATOR, is_operator=True,
                expected_revision=args.revision, confirm=getattr(args, "confirm", False),
            )
        except ValueError as exc:
            _group_fail(str(exc))
    print(json.dumps(result, indent=2))


def _group_kv_value(raw: str):
    """The stored value, decoded where it is JSON and as written where not,
    as the kv skill reads it: one bad row must not hide a namespace."""
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def cmd_group_kv_get(args):
    """Read one value. Archived groups too: archiving stops loading, not this."""
    config = _group_config(args)
    with db.get_db(config.db_path) as conn:
        result = db.group_kv_get(conn, args.group_id, args.namespace, args.key)
    if result is None:
        print(json.dumps({"status": "not_found"}))
        return
    print(json.dumps({
        "status": "ok", "value": _group_kv_value(result["value"]),
        "written_by": result["written_by"],
    }))


def cmd_group_kv_list(args):
    config = _group_config(args)
    with db.get_db(config.db_path) as conn:
        entries = db.group_kv_list(conn, args.group_id, args.namespace)
    print(json.dumps({"status": "ok", "entries": [
        {"key": e["key"], "value": _group_kv_value(e["value"]),
         "written_by": e["written_by"], "updated_at": e["updated_at"]}
        for e in entries
    ]}))


def _whatsapp_block_detail(blocked) -> str:
    """The open circuit's evidence, in full rather than fingerprinted.

    The private operator surface the masking rule exempts, the same exemption
    `user show` takes. The Meta message id is what an operator matches against
    the Meta billing page, and every other surface — the alert body, the
    notification panel, `doctor` — shows a fingerprint because each of them
    renders somewhere the id must not.
    """
    if not blocked:
        return ""
    detail = f" (opened {blocked.billing_blocked_at}"
    if blocked.billing_message_id:
        detail += f" by message {blocked.billing_message_id}"
    return detail + ")"


def cmd_whatsapp_billing_status(args):
    """Report the WhatsApp billable circuit without changing it.

    The read-only half, and it exists because the remedy is *check Meta
    billing, then unblock* and the id needed for the first step used to be
    obtainable only by doing the second: `clear_whatsapp_billing_block` takes
    the evidence with the block, so the one command that printed the id in
    full destroyed it in the same call.
    """
    config = load_config(Path(args.config) if args.config else None)
    with db.get_db(config.db_path) as conn:
        blocked = db.whatsapp_billing_block(conn)

    if not blocked:
        print("WhatsApp billing is not blocked.")
        return
    print(f"WhatsApp billing is blocked{_whatsapp_block_detail(blocked)}.")
    if config.whatsapp.cloud.billing_policy != "free_guard":
        # The row outlives the policy that reads it: switching to `allow_paid`
        # is one of the two documented ways to clear the circuit, and after it
        # nothing consults the row at all.
        print(
            f"It is not enforced under billing_policy = "
            f'"{config.whatsapp.cloud.billing_policy}".'
        )


def cmd_whatsapp_billing_unblock(args):
    """Close the WhatsApp billable circuit after checking Meta billing.

    Deliberately an operator action rather than anything automatic: the
    circuit is open because Meta reported that a message istota sent was
    billable, and only a person who has looked at the Meta billing page knows
    whether that was expected. `billing-status` is the read-only half, for
    reading the evidence *before* taking it away.
    """
    config = load_config(Path(args.config) if args.config else None)
    with db.get_db(config.db_path) as conn:
        blocked = db.whatsapp_billing_block(conn)
        cleared = db.clear_whatsapp_billing_block(conn)

    if not cleared:
        print("WhatsApp billing is not blocked; nothing to do.")
        return
    print(f"WhatsApp billing block cleared{_whatsapp_block_detail(blocked)}.")


#: How long `whatsapp pair` waits for somebody to scan, in seconds. WhatsApp
#: rotates the QR about every twenty, so this is roughly fifteen codes — long
#: enough to find the phone, short enough that a forgotten terminal does not
#: hold a sidecar against the session directory all day.
WHATSAPP_PAIR_TIMEOUT_SECONDS = 300.0


def _whatsapp_socket_is_live(path) -> bool:
    """Whether something is already listening on the bridge's socket.

    **This is the mode selector, and it used to be a refusal.** A live socket
    means a bridge is running and already holds the session directory, so
    `pair` attaches to it — it writes the durable pairing request the daemon's
    own poll services and follows the relay file — rather than refusing and
    sending an operator to stop two services first. A dead socket means nothing
    holds the directory, so `pair` spawns a sidecar of its own, which is the
    first-ever pair on a developer checkout and the compose seeding case.

    The answer has to be a connect: the inode outliving its process is exactly
    what `_unlink_stale` exists to clean up, so its presence says nothing. The
    connection is closed immediately and sends no `hello`, which a live bridge
    counts as one rejected connection — deliberately, because the alternative
    is deciding this from a file that may name a process that is gone.

    **What it still cannot see is a sidecar run as a unit of its own**, and
    this stage does not fix that. The daemon owns the listener, so with the
    daemon stopped the socket is gone and this reads False while a unit-run or
    compose-run sidecar is still holding the session directory. That is why
    own-sidecar mode prints the warning naming both processes before it spawns
    anything, and why the real guard remains an advisory lock inside the
    session directory taken by whichever process opens it, which needs a lock
    on the Node side.
    """
    import socket as socket_module

    try:
        with socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM) as sock:
            sock.settimeout(1.0)
            sock.connect(str(path))
        return True
    except OSError:
        return False


def _render_qr(payload: str) -> None:
    """Draw the pairing code in the terminal.

    **Drawn in this process, by `segno`.** It used to shell out to `qrencode`
    and print the raw payload where that package was absent, which made the
    host's package list decide whether a pairing could be completed at all —
    on the one host where an operator is least likely to be able to install
    something, at the moment they need it. A pure-Python renderer with no
    dependencies of its own costs less than the apt install it replaces.

    Rendering in-process is also the stronger handling of the credential. A QR
    *is* the pairing credential for the whole account: on the operator's own
    terminal at their own request it is theirs to see, but it now reaches no
    other process, no argv and no pipe, and it still goes nowhere durable —
    not through `logging`, not into a file. On success the payload itself is
    never printed, only the drawing of it.

    `error="l"` matches what WhatsApp's own client encodes at and keeps the
    code small enough to scan off an 80-column terminal; `compact=True` halves
    the line count by drawing two rows per character. A 217-byte payload comes
    out 31 lines by 61 columns.

    Falling back to the payload is kept for the case where the draw itself
    fails, because this runs on the bridge's read loop through a callback
    where a raise is swallowed with no `exc_info` — so a failure here would
    otherwise lose the code with nothing anywhere saying why.
    """
    import io

    try:
        import segno

        buf = io.StringIO()
        segno.make(payload, error="l").terminal(out=buf, compact=True)
        drawing = buf.getvalue()
    except Exception:
        drawing = ""

    if drawing:
        sys.stdout.write(drawing)
        sys.stdout.flush()
        print("Scan this from WhatsApp: Settings, Linked Devices, Link a device.")
        return

    print(
        "The code could not be drawn here. Render this payload locally — it "
        "is the pairing credential for the whole account, so do not paste it "
        "into a website:\n"
    )
    print(payload)
    print("\n  printf %s '<payload>' | qrencode -t ANSIUTF8\n")


#: The phrase `--reset` asks for in attach mode, matching `UNLINK_CHALLENGE`
#: in `web/src/routes/admin/connections/+page.svelte`. One spelling on both
#: surfaces, so an operator who has used one recognises the other. Short, and
#: not a word anybody types by reflex — the point is that it cannot arrive by
#: accident.
WHATSAPP_UNLINK_CHALLENGE = "unlink"

#: How often attach mode re-reads the request row and the relay file. The web
#: SSE stream polls at the same cadence and for the same reason: WhatsApp
#: rotates the code about every twenty seconds, so a one-second read is well
#: inside a rotation and costs one indexed read of a singleton row.
WHATSAPP_PAIR_POLL_SECONDS = 1.0

#: How long attach mode waits for the scheduler's gate to claim the row before
#: saying nothing has picked it up. That gate runs on every tick, so a second
#: is already generous; thirty is the spec's own number for the same message on
#: the web card, and it is a *warning* rather than a deadline — the row stays
#: live and a late scheduler still services it.
WHATSAPP_PAIR_PICKUP_SECONDS = 30.0

#: How long past the request's own deadline attach mode keeps reading before it
#: gives up. The row is closed by the scheduler's deadline arm, so a scheduler
#: that died mid-window leaves nothing to stamp it terminal and an unbounded
#: loop would wait for ever. The deployment's own `poll_interval` is *added* to
#: this rather than assumed to be the default, since the deadline arm stamps
#: `expired` up to one tick late and a fixed grace would make a healthy window
#: on a slow-polling deployment report that the poll was not running.
WHATSAPP_PAIR_GRACE_SECONDS = 15.0

#: Consecutive failed reads of the request row before attach mode stops
#: watching. A contended write lock is the ordinary failure on a per-tick
#: connection and the daemon's own poll treats it as a lost tick, so one is not
#: a reason to abandon a live window; a persistent one is.
WHATSAPP_PAIR_READ_FAILURES = 5

#: Said on every path that stops watching without the window having closed.
#: One sentence rather than three, because the operator's position is identical
#: whether they pressed Ctrl-C, the reads stopped answering, or nothing closed
#: the row: the window is in the daemon and a scan still completes it.
_WHATSAPP_WINDOW_STILL_OPEN = (
    "Any pairing window is still open in the daemon and a scan still "
    "completes it; cancel it from Admin, Connections if you meant to abandon "
    "it."
)

#: What to say on each state the row or the relay can report. The prose the
#: daemon wrote is printed under it, since that is where the unit, the remedy
#: and the archived path are named. `awaiting_scan` has no entry: the code
#: itself is what that state has to say.
#:
#: Keyed by `db`'s own constants rather than by literals, so a renamed state is
#: a key that moves with it rather than a note that silently stops printing —
#: `.get` answers `None` and this loop carries on. What that cannot catch is a
#: *new* state nobody wrote a note for, which is what the completeness test in
#: `tests/test_whatsapp_pair_cli.py` is for.
_WHATSAPP_PAIRING_NOTES = {
    db.WHATSAPP_PAIRING_REQUESTED:
        "Waiting for the daemon to pick the request up.",
    db.WHATSAPP_PAIRING_SERVICING:
        "The daemon is stopping the sidecar and clearing the session.",
    db.WHATSAPP_PAIRING_AWAITING_SIDECAR: (
        "The session was cleared. Waiting for the sidecar to come back — its "
        "supervisor restarts it on its own interval, 30s by default."
    ),
    db.WHATSAPP_PAIRING_SIDECAR_ABSENT: "The sidecar has not come back.",
    db.WHATSAPP_PAIRING_PAIRED:
        "Paired. The WhatsApp session is linked and open.",
    db.WHATSAPP_PAIRING_EXPIRED: "The pairing window closed without a scan.",
    db.WHATSAPP_PAIRING_FAILED: "The pairing request failed.",
}


def _whatsapp_attach_refusal(config) -> str | None:
    """Why attach mode may not write a pairing request, or `None`.

    **Both arms are about where the QR lands, and neither is the bridge's to
    apply.** The relay holds a full-account credential for the length of the
    window, and the bridge deliberately does not check its own path — the
    refusal lives on the caller's side because the answer needs
    `sandbox_plan`'s bind list, which a `transport/whatsapp` module cannot
    import without taking the executor's whole graph and a cycle. So
    `web_app.admin_whatsapp_pairing_start` carries one copy and this is the
    other: attach mode writes the *same* row through the *same* helper, so a
    CLI with no gate of its own would be a second door onto a window the route
    refuses.

    A **relative** path is refused rather than resolved, and the reason is
    sharper here than on the route. The scheduler writes the relay and this
    process reads it, each resolving a relative path against its own working
    directory — so a terminal started somewhere other than the daemon's reads
    a file that does not exist and sits showing no code while a live credential
    is published elsewhere. Silence about a live credential is worse than a
    refusal.

    Never raises: a path it cannot resolve is a refusal, not a traceback.
    """
    from .transport.whatsapp.baileys_bridge import default_pairing_relay_path

    try:
        relay = default_pairing_relay_path(config)
    except Exception:  # noqa: BLE001 — a refusal path must not traceback
        return (
            "[whatsapp.baileys] pairing_relay_path could not be resolved, so "
            "there is nowhere for the pairing code to be published."
        )
    if not relay.is_absolute():
        # **Which key to name depends on which one made it relative.**
        # `default_pairing_relay_path` falls back to `{db_path.parent}`, so a
        # relative `db_path` — the bare-`Config` shape doctor's
        # `config_visibility` gate exists for — produces a relative relay
        # through no act of the operator, and naming `pairing_relay_path` there
        # points at a key they never set.
        configured = (config.whatsapp.baileys.pairing_relay_path or "").strip()
        culprit = (
            "[whatsapp.baileys] pairing_relay_path" if configured
            else "db_path, which it is derived from"
        )
        return (
            f"The pairing relay would be written to a relative path ({relay}), "
            "so this terminal and the daemon would each resolve it against "
            f"their own working directory. Set {culprit} to an absolute path."
        )
    try:
        from istota.sandbox import plan as sandbox_plan

        bound = sandbox_plan.sandbox_bound_reason(config, relay)
    except Exception:  # noqa: BLE001 — same reason
        # Its own arm rather than a `bound` sentinel: "the sandbox binds
        # (unresolvable)" names a collision that was never observed, and a
        # refusal an operator cannot act on is worse than one that says which
        # question could not be answered.
        return (
            f"Whether {relay} sits inside a directory the task sandbox binds "
            "could not be settled, so no pairing window was opened. Check "
            "[whatsapp.baileys] pairing_relay_path and the paths in "
            "[security]."
        )
    if bound is not None:
        return (
            f"The pairing code would be published to {relay}, which the task "
            f"sandbox binds ({bound}) — a model task could read it and link "
            "itself as a device. Point [whatsapp.baileys] pairing_relay_path "
            "outside it and restart istota. Only on an install without "
            "containers can you stop the daemon and any sidecar unit instead "
            "and pair from this terminal, which writes no relay file at all."
        )
    return None


def _whatsapp_confirm_unlink(
    *, non_interactive: str, lead_in: tuple[str, ...],
) -> bool:
    """Ask for the unlink phrase. `False` for anything but an exact match.

    **The same confirmation discipline as the web's destructive control, not a
    quieter one.** `--reset` in attach mode writes `pairing_force` on the row,
    which is the whole carrier of "I accept disconnecting a session that is
    working" across the two processes — so it is collected the way the pane
    collects it, by typing a phrase, rather than by a flag that a replayed
    shell line or a script could carry.

    **A terminal is required and there is no flag to skip it.** That is not
    strictness for its own sake: `pair --reset` draws a QR and waits for a human
    to scan it off a phone, so it can do nothing useful without one anyway, and
    a `--yes` would exist only to let the destructive half run unattended.
    `restore-session` inherits the rule rather than earning it separately — it
    displaces a live credential, which is not a thing to do from a script.

    **The prose is the caller's and the phrase is not.** Two verbs displace a
    working session and each has to say what it is about to do in its own
    words, while the challenge itself stays one string: an operator who has
    typed it once should not have to learn a second. Read from `sys.stdin`
    directly rather than through `input()`, which reaches for the process's real
    stdin when `sys.stdin` has been replaced — so the prompt would be
    unanswerable in a test and this gate untestable.
    """
    stream = sys.stdin
    try:
        interactive = stream is not None and stream.isatty()
    except (AttributeError, ValueError):
        interactive = False
    if not interactive:
        print(non_interactive, file=sys.stderr)
        return False
    for line in lead_in:
        print(line)
    sys.stdout.write(f"Type {WHATSAPP_UNLINK_CHALLENGE} to confirm: ")
    sys.stdout.flush()
    try:
        typed = stream.readline()
    except (OSError, ValueError):
        typed = ""
    except KeyboardInterrupt:
        # Ctrl-C at a confirmation prompt means no, and it should read as one
        # sentence rather than as a traceback: nothing here has been written
        # yet, so there is nothing for a stack trace to explain.
        typed = ""
    if typed.strip() != WHATSAPP_UNLINK_CHALLENGE:
        print("\nNot confirmed. Nothing was changed.", file=sys.stderr)
        return False
    return True


def _whatsapp_cli_actor() -> str:
    """Who to record as having asked. Prose on the row, never an identity.

    `cli:` prefixed so an admin reading the row or the notification can tell a
    terminal request from a web one. It reaches `task_alert._slug`, a log line
    and the admin pane and nothing else — the pairing notification is addressed
    to the deployment's admins rather than to this name.
    """
    import getpass

    try:
        return f"cli:{getpass.getuser()}"
    except Exception:  # noqa: BLE001 — no passwd entry for this uid
        return "cli"


def _scheduler_poll_interval(config) -> float:
    """The deployment's task-poll interval, or 0 where it cannot be read.

    Defensive rather than a plain attribute read, because its one caller is
    inside the never-raise follow loop and the value only widens a grace
    period: a config this cannot reach costs an earlier give-up message, which
    is the pre-existing behaviour, and never a traceback mid-pairing.
    """
    try:
        interval = float(config.scheduler.poll_interval)
    except (AttributeError, TypeError, ValueError):
        return 0.0
    return interval if math.isfinite(interval) and interval > 0 else 0.0


def _as_relay_text(value) -> str:
    """A relay string field, or empty. The CLI's `web_app._as_int` counterpart.

    `read_relay` validates the three fields its own deadline and window checks
    need and hands everything else back as the file held it, so a caller that
    interpolates or draws one has to narrow it. Empty rather than `str(value)`,
    because for the payload "not a string" means the file is not one this
    process wrote and drawing it would be worse than saying there is no code.
    """
    return value if isinstance(value, str) else ""


def _whatsapp_pairing_view(config) -> dict | None:
    """The request row joined to the live relay, or `None` where none exists.

    **The sibling of `web_app._pairing_state_payload`, and deliberately not
    shared with it.** That one is **authoritative for the shared rule** — it
    landed with the routes and the reader-side terminal check was specified
    against it — and `tests/test_whatsapp_pairing_parity.py` is what holds the
    two in step, driving both against one row and one relay file and stating
    the divergences.

    What they share is the rule, which is six lines: the row first and its
    terminal state as a veto, then the relay matched on the row's **current**
    `window_id`, then the live state and message winning over the row's.

    What differs is the **return shape**, and that is the whole ground for two
    copies. It is not that the payload never enters the web process — it does,
    since `_pairing_state_payload` reads `live.get("qr")` to compute
    `qr_available` — it is that the payload never *leaves* it: a shared
    function returning the code would put a full-account credential in the
    frame that builds a route's response body, and this caller is the one
    legitimate consumer of it, since a terminal is where an operator asked for
    it. The web copy also prefers the relay's own `expires_at` where this one
    always takes the row's; both are stated in the parity test.

    That id is not the one `request_whatsapp_pairing` returned. The row adopts
    the bridge's own window id when a window actually opens, because the relay
    file carries that one — so a reader pinned to the request id stops seeing
    the relay at the first real transition.
    """
    from .transport.whatsapp import pairing_relay
    from .transport.whatsapp.baileys_bridge import default_pairing_relay_path

    with db.get_db(config.db_path) as conn:
        row = db.read_whatsapp_pairing(conn)
    if row is None:
        return None
    terminal = row["state"] in db.WHATSAPP_PAIRING_TERMINAL_STATES
    live = None
    if not terminal and row["window_id"]:
        live = pairing_relay.read_relay(
            default_pairing_relay_path(config),
            expected_window_id=row["window_id"],
        )
    return {
        "state": live["state"] if live is not None else row["state"],
        "row_state": row["state"],
        "terminal": terminal,
        "window_id": row["window_id"],
        # The live window's prose while one is publishing, the row's otherwise
        # — and the row's is the one carrying the archived path, which is the
        # only durable record of where the old credential went.
        "message": (live or {}).get("message") or row["message"],
        "expires_at": db.sql_epoch_from_datetime(row["expires_at"]),
        # `str` or nothing. `read_relay` type-checks `window_id`, `state` and
        # `expires_at` and passes the rest through as the file held it, and
        # `_render_qr` is annotated `str` — its `segno.make` would raise on
        # anything else and degrade to *printing* the value, which is the one
        # thing this payload must not do on a fallback path.
        "qr": _as_relay_text((live or {}).get("qr")),
        "qr_seq": (live or {}).get("qr_seq") or 0,
        # What the follower pins on. The window id cannot be that, since the
        # row rotates onto the bridge's own at the first transition; this pair
        # is stamped once per request and never rewritten.
        "requested_at": row["requested_at"],
        "requested_by": row["requested_by"],
    }


def _whatsapp_pair_attached(config, socket_path, *, reset: bool) -> int:
    """Pair through the bridge that is already running. ISSUE-496's way out.

    A live socket means a bridge holds the session directory, and two Baileys
    clients on one auth state corrupt it — so this mode spawns **no sidecar**
    and touches **no session directory**. It writes the durable request row the
    scheduler's gate polls, and then does what the admin pane does: follows the
    row, reads the relay file, and draws each code as it arrives.

    The daemon performs the destructive half, on evidence this process does not
    have: it sends the sidecar a `shutdown` frame and waits for the link drop
    that frame caused, which is what says nothing holds the directory when it
    moves.

    So this is not a second implementation of pairing. It is the same request a
    web admin writes, from a terminal, and a window one of them opens is
    visible to the other.
    """
    from .transport.whatsapp.baileys_bridge import (
        configured_pairing_window_seconds,
    )

    print(
        f"A WhatsApp bridge is listening on {socket_path}, so this pairs "
        "through it rather than starting a sidecar of its own.",
    )
    refusal = _whatsapp_attach_refusal(config)
    if refusal is not None:
        print(refusal, file=sys.stderr)
        return 1
    # **The already-in-progress refusal is pre-read ahead of the prompt**, so
    # nobody types a confirmation phrase and is then told nothing was written.
    # Best-effort and deliberately not authoritative: the SQL guard inside
    # `request_whatsapp_pairing` is what decides the race, and a read that
    # cannot answer must not refuse a pairing on its own.
    if _whatsapp_pairing_is_open(config):
        print(_WHATSAPP_PAIRING_IN_PROGRESS, file=sys.stderr)
        return 1
    if reset and not _whatsapp_confirm_unlink(
        non_interactive=(
            "--reset disconnects the current WhatsApp session, so it asks for "
            "a typed confirmation and there is no flag to skip it. Run it from "
            "a terminal — pairing needs somebody to scan the code off a phone "
            "in any case."
        ),
        lead_in=(
            "Re-pairing moves the current WhatsApp session aside and "
            "disconnects it. Nothing is deleted: the old credential is kept "
            "in a timestamped sibling directory.",
            "If the session has already reported itself unlinked, a plain "
            "`istota whatsapp pair` does this without the confirmation.",
        ),
    ):
        return 1

    try:
        with db.get_db(config.db_path) as conn:
            request_id = db.request_whatsapp_pairing(
                conn,
                _whatsapp_cli_actor(),
                window_seconds=configured_pairing_window_seconds(config),
                force=reset,
            )
            # **Read back in the same block as the write**, which is what the
            # follower pins on. Seeding that pin from the follower's own first
            # tick leaves a second in which a replacement request is adopted as
            # this operator's — the failure the pin exists for, narrowed rather
            # than closed. One statement later is not zero, and the residual is
            # stated in `_whatsapp_follow_pairing`.
            #
            # Guarded on its own, because by this point the request **has been
            # written**: letting a failed read-back escape to the handler below
            # would report a failed write over a request that landed, and the
            # follower already seeds the pin from its first tick when handed
            # nothing. So the cost of losing this read is the narrowing, not
            # the pairing.
            try:
                row = db.read_whatsapp_pairing(conn) if request_id else None
            except Exception:  # noqa: BLE001 — see above
                row = None
    except Exception as exc:  # noqa: BLE001 — an operator wants a sentence
        print(
            f"The pairing request could not be written to {config.db_path}: "
            f"{type(exc).__name__}. Is this the host the daemon runs on?",
            file=sys.stderr,
        )
        return 1
    if request_id is None:
        print(_WHATSAPP_PAIRING_IN_PROGRESS, file=sys.stderr)
        return 1

    print("Requested. Waiting for the daemon to pick it up.")
    following = None if row is None else (row["requested_at"], row["requested_by"])
    return _whatsapp_follow_pairing(config, following=following)


#: Said by two callers — the pre-read ahead of the confirmation prompt and the
#: authoritative SQL guard's own refusal — so the operator sees one sentence
#: whichever of them answered.
_WHATSAPP_PAIRING_IN_PROGRESS = (
    "A WhatsApp pairing request is already in progress, so this one was not "
    "written. Wait for it to finish, or cancel it from Admin, Connections."
)


def _whatsapp_pairing_is_open(config) -> bool:
    """Whether a pairing request is already live. `False` where unknown.

    Deliberately optimistic on a read it cannot make: this only exists to move
    a refusal ahead of a typed prompt, and a database blip must not refuse a
    pairing the authoritative guard would have allowed.
    """

    try:
        with db.get_db(config.db_path) as conn:
            row = db.read_whatsapp_pairing(conn)
    except Exception:  # noqa: BLE001 — see above
        return False
    return row is not None and row["state"] not in (
        db.WHATSAPP_PAIRING_TERMINAL_STATES
    )


def _whatsapp_follow_pairing(config, *, following: tuple | None = None) -> int:
    """Follow the request row to its outcome, drawing each code. The exit code.

    **Two wall-clock ceilings, because the row's own belongs to the
    scheduler.** The arm that closes a wedged row runs in the daemon's poll, so
    a scheduler that died mid-window leaves nothing to stamp the row terminal,
    and an unbounded loop would then wait for ever on a code that cannot come.
    The row's deadline is re-read every tick rather than captured once, since
    it is refreshed from the request's to the window's when one opens — and
    `WHATSAPP_PAIR_TIMEOUT_SECONDS` is the backstop for a row whose deadline
    cannot be read at all, where `None` means "nothing to compare against"
    rather than "expired" and so bounds nothing by itself. No writer produces
    such a row today, which makes that arm a guard rather than a fix.

    The grace on the row's deadline carries the **scheduler's poll interval**,
    which is operator-settable: the deadline arm stamps `expired` up to one
    tick late, so a fixed grace makes a perfectly healthy window on a
    slow-polling deployment report that the poll is not running.

    Each code is drawn **once per rotation**, not once per tick: WhatsApp
    rotates the payload about every twenty seconds and this reads every second,
    so redrawing on every read would scroll the operator's terminal past the
    code they were about to scan.

    What a rotation is compared on is the **payload**, not `qr_seq`, and the
    difference is a silent failure rather than a preference. `read_relay`
    returns that counter exactly as the file held it — `web_app` coerces it
    with `_as_int` for the same reason — so a relay whose `qr_seq` is missing
    or unusable reads as 0, which is what this loop starts at, and the code
    would never be drawn at all. The payload is the thing a rotation changes,
    and it is already in the caller's frame on every tick, so comparing it
    holds nothing this loop was not holding anyway.

    **A read that fails is a skipped tick, not the end of the watch.** The
    ordinary failure on a per-tick connection is a contended write lock, and
    the daemon's own poll treats exactly that as a lost tick costing nothing —
    where ending the watch abandons a live window that keeps publishing a
    full-account credential with nobody looking at it. Only
    `WHATSAPP_PAIR_READ_FAILURES` consecutive failures give up, and that path
    says what Ctrl-C says, because the window is in the same state either way.

    Ctrl-C leaves the window open deliberately. It lives in the daemon, and a
    scan that lands while nobody is watching still pairs — closing it from here
    would abandon a window whose session directory has already moved aside.
    """
    import time


    started = time.monotonic()
    drawn = ""
    # `requested` is pre-seeded: the caller has just said the same thing.
    said = {db.WHATSAPP_PAIRING_REQUESTED}
    pickup_warned = False
    read_failures = 0
    grace = WHATSAPP_PAIR_GRACE_SECONDS + _scheduler_poll_interval(config)
    try:
        while True:
            try:
                view = _whatsapp_pairing_view(config)
            except Exception as exc:  # noqa: BLE001 — a read must not raise past here
                read_failures += 1
                if read_failures < WHATSAPP_PAIR_READ_FAILURES:
                    time.sleep(WHATSAPP_PAIR_POLL_SECONDS)
                    continue
                print(
                    "\nThe pairing request could not be read "
                    f"{read_failures} times running ({type(exc).__name__}), "
                    "so this stopped watching. " + _WHATSAPP_WINDOW_STILL_OPEN,
                    file=sys.stderr,
                )
                return 1
            read_failures = 0
            if view is None:
                # Cleared from under us: a web admin's cancel landing between
                # two reads, or the poll's own row-without-id escape.
                print(
                    "\nThe pairing request is gone — something else closed it.",
                    file=sys.stderr,
                )
                return 1

            # **The row is a singleton, so it can become somebody else's.** A
            # web admin may write a fresh request in the second between this
            # one going terminal and the next read, and following it would
            # report their outcome as this operator's — including a `paired`
            # and an exit 0 over a re-pair that had just failed. Pinned on the
            # request stamp rather than the window id, which the row rotates
            # onto the bridge's own at the first transition.
            #
            # `following` comes from the caller's own read-back, in the same
            # block as the write. Seeded here instead, a replacement landing
            # before the first tick would be adopted as this operator's. Two
            # residuals stand: the stamp is one-second resolution and
            # `requested_by` is the OS user, so two CLI requests by one user
            # inside one second are indistinguishable, and the read-back is one
            # statement after the write rather than zero.
            identity = (view["requested_at"], view["requested_by"])
            if following is None:
                following = identity
            elif identity != following:
                print(
                    "\nA different pairing request replaced this one, so its "
                    "outcome is not reported here. Check Admin, Connections.",
                    file=sys.stderr,
                )
                return 1

            if view["qr"] and view["qr"] != drawn:
                drawn = view["qr"]
                print()
                _render_qr(view["qr"])

            state = view["state"]
            if state not in said:
                said.add(state)
                note = _WHATSAPP_PAIRING_NOTES.get(state)
                if note:
                    print(f"\n{note}")
                if view["message"]:
                    print(view["message"])

            if view["terminal"]:
                return 0 if view["row_state"] == db.WHATSAPP_PAIRING_PAIRED else 1

            if (
                not pickup_warned
                and time.monotonic() - started >= WHATSAPP_PAIR_PICKUP_SECONDS
                and view["row_state"] == db.WHATSAPP_PAIRING_REQUESTED
            ):
                pickup_warned = True
                print(
                    "\nNo bridge has picked this request up. Either the "
                    "scheduler is not running — `systemctl status "
                    "istota-scheduler` on the Ansible shape — or whatever is "
                    "listening on the bridge socket is not a daemon, which is "
                    "what another `istota whatsapp pair` on this host looks "
                    "like. Still waiting.",
                    file=sys.stderr,
                )

            # Naming the poll as the *only* explanation is what the pickup
            # warning above corrects: a listener that is not a daemon's has
            # nothing polling behind it and no poll is at fault.
            deadline = view["expires_at"]
            expired = (
                deadline is not None and time.time() > deadline + grace
            )
            if expired or time.monotonic() - started > (
                WHATSAPP_PAIR_TIMEOUT_SECONDS + grace
            ):
                print(
                    "\nNothing has closed this pairing request, so either the "
                    "daemon's poll is not running or nothing was listening for "
                    "it. The request closes on its own at the next tick of a "
                    "scheduler. " + _WHATSAPP_WINDOW_STILL_OPEN,
                    file=sys.stderr,
                )
                return 1

            time.sleep(WHATSAPP_PAIR_POLL_SECONDS)
    except KeyboardInterrupt:
        print("\nStopped watching. " + _WHATSAPP_WINDOW_STILL_OPEN, file=sys.stderr)
        return 1


async def _whatsapp_pair(config, argv, *, reset: bool = False) -> int:
    import asyncio

    from .transport.whatsapp.baileys_bridge import (
        BaileysBridge, SessionResetIncomplete, SessionResetRefused,
    )

    bridge = BaileysBridge(config, sidecar_argv=argv, on_qr=_render_qr, spool=False)
    reset_done = False
    try:
        # `start()` is **inside** the `try`, which is the shape the bridge's
        # own `stop()` is written for: it opens the socket before it creates
        # the worker, so a failure past that point leaves the inode behind and
        # the next attempt meets the live-socket refusal its own predecessor
        # left. An exception here is also an operator's traceback rather than
        # a sentence, so it is caught and named.
        try:
            await bridge.start()
        except Exception as exc:
            print(
                f"The WhatsApp sidecar bridge could not start: "
                f"{type(exc).__name__}. Check that nothing else holds "
                f"{bridge.status.socket_path} and that its directory is "
                "writable.",
                file=sys.stderr,
            )
            return 1
        deadline = asyncio.get_running_loop().time() + WHATSAPP_PAIR_TIMEOUT_SECONDS
        while asyncio.get_running_loop().time() < deadline:
            status = bridge.status
            if status.ready:
                print("\nPaired. The WhatsApp session is linked and open.")
                print(f"The session lives at {status.session_dir} (0700).")
                return 0
            if status.fatal_is_permanent:
                if reset and not reset_done:
                    # **Once, and the bridge holds that bound as well.** A
                    # second fatal after a reset is a fresh session directory
                    # that also failed, which another move cannot fix — and
                    # spinning on it is the reconnect churn ISSUE-497 removed,
                    # reintroduced one level up.
                    try:
                        moved = await bridge.reset_session()
                    except SessionResetIncomplete as exc:
                        # The one failure where a path has to reach the
                        # operator: the credential is no longer where they
                        # left it and nothing else will name where it went.
                        print(
                            f"\n{exc}\nThe old WhatsApp session is at "
                            f"{exc.moved_to}. Nothing was deleted.",
                            file=sys.stderr,
                        )
                        return 1
                    except (SessionResetRefused, OSError) as exc:
                        print(
                            f"\nThe session could not be moved aside: {exc}",
                            file=sys.stderr,
                        )
                        return 1
                    reset_done = True
                    print(
                        "\nThe unusable session was moved to "
                        f"{moved}. Nothing was deleted; remove it yourself "
                        "once the new pairing works."
                        if moved is not None else
                        "\nThere was no session directory to move aside.",
                    )
                    print("A new code will appear below.\n")
                    # A fresh deadline, because the operator has not been
                    # shown a code yet: the one that just expired was spent
                    # waiting for the sidecar to report a session that could
                    # never open.
                    deadline = (
                        asyncio.get_running_loop().time()
                        + WHATSAPP_PAIR_TIMEOUT_SECONDS
                    )
                    continue
                if reset_done:
                    # **Not the `--reset` remedy again.** The old credential
                    # is already out of the way and this is a *fresh* session
                    # directory failing, so the fault is not the one the flag
                    # fixes and another move would be the retry loop it is
                    # bounded to prevent. Naming `status.session_dir` here
                    # would also name the new directory rather than the one
                    # that was set aside.
                    print(
                        "\nThe new session could not be used either, so the "
                        "old credential was not the problem. Check the "
                        "sidecar's own log, `sidecar.log` in the session "
                        "directory, before pairing again.",
                        file=sys.stderr,
                    )
                    return 1
                print(
                    "\nThe sidecar reported the session cannot be used. Run "
                    "`istota whatsapp pair --reset` to move "
                    f"{status.session_dir} aside — it is kept, not deleted — "
                    "and pair again.",
                    file=sys.stderr,
                )
                return 1
            await asyncio.sleep(0.25)
    finally:
        await bridge.stop()
    print(
        "\nTimed out waiting for the code to be scanned.", file=sys.stderr,
    )
    return 1


def cmd_whatsapp_pair(args):
    """Link this deployment's WhatsApp number by scanning a QR code.

    The Baileys equivalent of Meta's business-account setup, and the whole of
    it: the credential is a paired WhatsApp Web session, so there is nothing
    to put in `config.toml` and nothing to copy out of a console.

    **Two modes, selected by whether a bridge is listening**, and the same
    reason decides both: two Baileys clients on one auth state corrupt it —
    each rotates keys the other then fails to decrypt with — so the session
    directory is a single-writer resource and only one process may be its
    writer. Detected by connecting to the bridge's socket, since the inode
    outliving its process is ordinary.

    **Attach mode**, when a bridge is live. This process spawns nothing and
    touches no session directory: it writes the durable pairing request the
    daemon's own poll services and then follows the relay file, drawing each
    code. The daemon performs the destructive half on evidence this process
    does not have — a `shutdown` frame and the link drop that frame caused —
    and it is the same request a web admin writes from Admin, Connections, so
    a window one of them opens is visible to the other. That is what retires
    the stop-two-services procedure.

    **Own-sidecar mode**, when no bridge is listening. Today's behaviour,
    unchanged: it starts a sidecar of its own, which is the first-ever pair on
    a developer checkout and how a compose deployment's session directory is
    seeded. It is also the fallback for every state the daemon cannot recover
    from itself.

    **The selector reaches one of the two shapes, and the gap is stated rather
    than papered over.** The daemon owns the listener, so with the daemon
    stopped the socket is gone and the probe is silent — while a sidecar run as
    its own systemd unit or compose service is still running and still holding
    the session directory. Own-sidecar mode therefore names the sidecar as well
    as the daemon before it spawns anything. A real guard is an advisory lock inside the session directory
    taken by whichever process opens it, which needs a lock on the Node side
    and belongs with the unit that runs it.

    Own-sidecar mode is also what makes one *recovery* work, which the bridge's
    supervisor records as this command's debt: a permanent fatal stops the
    respawn loop, so on the combined `istota serve` shape nothing is left that
    could send the `ready` which clears the latch. Stopping the daemon and
    running this spawns a sidecar of its own, pairs, and the next start comes
    up clean — the remedy the log line names, working.

    **`--reset` is what makes it work on the state it most often fails on**
    (ISSUE-496), and it reaches the destructive half in either mode. A
    `logged_out` session leaves `creds.json` naming a device WhatsApp has
    unlinked, and `useMultiFileAuthState` reads that as a registered account
    and attempts a login rather than emitting a code — so the one thing that
    could resolve the state is the one thing that cannot happen while the file
    is there, and this command met the same wall as every restart did, printing
    the remedy rather than performing it. The flag moves the directory to a
    timestamped sibling and pairs into a fresh one, and it deletes nothing: an
    operator who reaches for it on a session that was only unreachable has lost
    no keys.

    **What `--reset` costs differs per mode, so what it asks for does too.** In
    own-sidecar mode `reset_session` acts only on a session that has reported a
    permanent fault, so there is nothing working to disconnect and the flag is
    the whole confirmation. In attach mode it writes `pairing_force`, which is
    what lets the daemon disconnect a session that *is* working — the web's
    destructive control collects a typed phrase for exactly that, so this
    collects the same one. A bare `pair` needs no confirmation and is the short
    route when the session has already reported itself unlinked.
    """
    config = load_config(Path(args.config) if args.config else None)
    if config.whatsapp.provider != "baileys":
        print(
            f'[whatsapp] provider = "{config.whatsapp.provider}", which pairs '
            "through Meta's business setup rather than a QR code.",
            file=sys.stderr,
        )
        return 1

    from .transport.whatsapp.baileys_bridge import (
        default_socket_path, in_tree_sidecar_argv, resolve_sidecar_argv,
    )

    socket_path = default_socket_path(config)
    if _whatsapp_socket_is_live(socket_path):
        return _whatsapp_pair_attached(config, socket_path, reset=args.reset)

    # The sidecar this spawns refuses to start until an older install's
    # session has been moved into the state directory (ISSUE-1216).
    from .transport.whatsapp import state_move
    if not state_move.settle(config):
        print(
            "The WhatsApp session could not be moved into "
            f"{socket_path.parent}; the reason is in the log line "
            "`whatsapp.state_move_failed`. The old files are left in place.",
            file=sys.stderr,
        )
        return 1

    # The configured command first, then the program in this checkout. The
    # daemon takes only the first — an in-tree fallback there would spawn a
    # second sidecar beside a unit-run one on the Ansible shape, which is two
    # Baileys clients on one auth state. Pairing is the case the fallback is
    # for: a developer machine, or a clone with no deployment wiring.
    argv = resolve_sidecar_argv(config) or in_tree_sidecar_argv()
    if not argv:
        print(
            "No WhatsApp sidecar command could be resolved. Set "
            "[whatsapp.baileys] sidecar_command to the command that runs "
            "docker/whatsapp-baileys/index.js, and make sure `node` is "
            "installed and its dependencies are present (`npm ci` in that "
            "directory).",
            file=sys.stderr,
        )
        return 1

    print("Starting the WhatsApp sidecar. A code will appear below.")
    print(
        "If a sidecar runs as a unit of its own on this host, stop it first: "
        "two Baileys clients sharing one session directory corrupt it, and "
        "only a bridge listening on the socket above is detected here.",
    )
    print("Open WhatsApp on the phone holding this number, then: Settings, "
          "Linked Devices, Link a device.\n")
    import asyncio

    return asyncio.run(_whatsapp_pair(config, argv, reset=args.reset))


def cmd_whatsapp_restore_session(args):
    """Put an archived WhatsApp session back, parking the live one beside it.

    **The recovery for a host already in ISSUE-504's state.** A scheduler
    restart during an open pairing window used to leave a deployment unpaired
    with its credential at a timestamped sibling, and getting it back meant
    composing `mv` against a full-account credential, as root, on a host where
    WhatsApp was already down — ISSUE-496's own argument, one state over.
    Adoption stops that state being reached; this is what gets a host out of it,
    and it is equally the undo for a `pair --reset` aimed at the wrong session.

    **Own-sidecar mode only, and the refusal is the same one `reset_session`
    carries.** A bridge answering on the socket is a live writer of the session
    directory, and this process cannot establish anything about a sidecar run
    as its own unit — so a live socket is a refusal naming both, rather than a
    guess. Writing a credential into a directory a second Baileys client is
    using is the auth-state corruption every guard on this path exists to
    prevent.

    **It deletes nothing.** Whatever stands at the live name is parked at a
    timestamped sibling of its own, so running the command again against that
    stamp undoes it. `--list` changes nothing at all.
    """
    config = load_config(Path(args.config) if args.config else None)
    if config.whatsapp.provider != "baileys":
        print(
            f'[whatsapp] provider = "{config.whatsapp.provider}", which keeps '
            "no session directory of its own.",
            file=sys.stderr,
        )
        return 1

    from .transport.whatsapp.baileys_bridge import (
        ARCHIVE_STAMP_FORMAT,
        SessionResetIncomplete,
        default_session_dir,
        default_socket_path,
        dir_holds_a_session,
        newest_restorable_archive,
        restore_session_archive,
        session_archives,
    )

    session_dir = default_session_dir(config)
    archives = session_archives(session_dir)

    if args.list_archives:
        if not archives:
            print(f"No archived WhatsApp sessions beside {session_dir}.")
            return 0
        print(f"Archived WhatsApp sessions beside {session_dir}:")
        for archive in archives:
            # The same predicate the restore uses, so a listing cannot promise
            # a stamp the restore would then refuse.
            held = "session" if dir_holds_a_session(archive) else "logs only"
            print(f"  {archive.name}  ({held})")
        return 0

    if _whatsapp_socket_is_live(default_socket_path(config)):
        print(
            "A WhatsApp bridge is running, so it is holding the session "
            "directory. Stop the istota daemon and any sidecar unit or "
            "compose service, then run this again.",
            file=sys.stderr,
        )
        return 1

    if args.date:
        wanted = f"{session_dir.name}.{args.date}"
        archive = next(
            (entry for entry in archives if entry.name == wanted), None,
        )
        if archive is None:
            print(
                f"No archived WhatsApp session with stamp {args.date}. Run "
                "`istota whatsapp restore-session --list` to see what is "
                f"there; the stamp format is {ARCHIVE_STAMP_FORMAT}.",
                file=sys.stderr,
            )
            return 1
    else:
        archive = newest_restorable_archive(session_dir)
        if archive is None:
            print(
                f"No archived WhatsApp session beside {session_dir} holds "
                "credentials to restore. Pair from scratch with `istota "
                "whatsapp pair`.",
                file=sys.stderr,
            )
            return 1

    # **Said on every path, including the one that asks for nothing.** The
    # socket probe above sees the daemon and only the daemon, and the daemon is
    # stopped by the time anybody runs this — so a sidecar run as its own unit
    # or compose service is exactly the writer nothing here can detect, and
    # renaming the directory out from under it is the auth-state corruption
    # every other guard on this path exists to prevent. `cmd_whatsapp_pair`
    # prints the same warning before it spawns, for the same reason.
    print(
        "If a sidecar runs as a unit of its own on this host, stop it before "
        "continuing: two Baileys clients sharing one session directory "
        "corrupt it, and only a bridge listening on the socket is detected "
        "here.",
    )

    # Only when there is something to displace. The ordinary recovery runs
    # against the empty directory a failed re-pair left, where nothing is at
    # risk and a prompt would be ceremony on a host that is already down.
    if dir_holds_a_session(session_dir) and not _whatsapp_confirm_unlink(
        non_interactive=(
            "Restoring over a live WhatsApp session displaces it, so it asks "
            "for a typed confirmation and there is no flag to skip it. Run it "
            "from a terminal."
        ),
        lead_in=(
            f"{session_dir} already holds a session. Restoring moves it aside "
            "to a timestamped sibling and puts the archive in its place. "
            "Nothing is deleted.",
            "Run `istota whatsapp restore-session --list` first if you are "
            "not sure which archive you want.",
        ),
    ):
        return 1

    try:
        restored, parked = restore_session_archive(session_dir, archive)
    except SessionResetIncomplete as exc:
        # The one failure an operator has to act on by hand, so it names the
        # path the only copy of their live session is now at.
        print(f"{exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(
            f"The WhatsApp session could not be restored: "
            f"{type(exc).__name__}. Nothing was changed.",
            file=sys.stderr,
        )
        return 1

    # **The pairing request is over, and leaving it open undoes the restore.**
    # The row this recovers from is a non-terminal one whose deadline may not
    # have passed — the operator can be back inside the window — so the next
    # scheduler tick would adopt it, arm a window over the session just put
    # back, and latch `_session_unpaired`, refusing every send until a
    # `ready` arrives. Clearing it is safe here for the reason the whole
    # command is: a bridge answering the socket was already refused above, so
    # no live window can own this row. Best effort, after the credential has
    # moved: a database this cannot reach is worth a warning and not a failed
    # restore, since the files are already where they belong.
    try:
        with db.get_db(config.db_path) as conn:
            if db.clear_whatsapp_pairing(conn):
                print("The pending pairing request was cleared.")
    except Exception as exc:  # noqa: BLE001 — the restore already succeeded
        print(
            f"The session was restored, but the pending pairing request could "
            f"not be cleared ({type(exc).__name__}). Cancel it from Admin, "
            "Connections once the daemon is up, or the next poll will re-arm "
            "a pairing window over the session just restored.",
            file=sys.stderr,
        )

    print(f"Restored {restored} to {session_dir}.")
    if parked is not None:
        print(f"The session that was there is at {parked}.")
    print(
        "Start the istota daemon and the sidecar unit. If WhatsApp has "
        "unlinked this device, `istota whatsapp pair --reset` pairs a new one.",
    )
    return 0


def cmd_calendar_discover(args):
    """Discover calendars accessible to the istota bot."""
    from .skills.calendar import get_caldav_client, list_calendars
    config = load_config(Path(args.config) if args.config else None)

    if not config.caldav_url or not config.caldav_username or not config.caldav_password:
        print("Error: CalDAV settings not configured", file=sys.stderr)
        print("Required: caldav_url, caldav_username, caldav_password in config", file=sys.stderr)
        sys.exit(1)

    try:
        with get_caldav_client(
            config.caldav_url,
            config.caldav_username,
            config.caldav_password,
        ) as client:
            calendars = list_calendars(client)

            if not calendars:
                print("No calendars found")
                return

            print(f"Found {len(calendars)} calendar(s):\n")
            for name, url in calendars:
                # Determine if owned or shared based on URL path
                is_owned = f"/calendars/{config.caldav_username}/" in url
                ownership = "owned" if is_owned else "shared"
                print(f"  {name}")
                print(f"    URL: {url}")
                print(f"    Type: {ownership}")
                print()

    except Exception as e:
        print(f"Error connecting to CalDAV server: {e}", file=sys.stderr)
        sys.exit(1)


def cmd_push_test(args):
    """Send an operator-requested alert to each registered device, through dispatch's seam."""
    import time

    from istota.notifications.keepers import accounts_kept_by
    from istota.push import delivery, devices, envelope
    from istota.push.preferences import push_badge_count

    config = load_config(Path(args.config) if args.config else None)
    if not config.push.enabled:
        print("Push notifications are disabled; enable [push] first.", file=sys.stderr)
        return 1
    signing_key = None
    if config.push.content == "private":
        try:
            signing_key = envelope.load_signing_key(config.push.signing_key_path)
        except envelope.KeyFileError as exc:
            print(f"Private push is configured but {exc}; run `istota push keygen` "
                  "(`istota-stack push-key create` on the stack) or fix the path.",
                  file=sys.stderr)
            return 1
    try:
        with db.get_db(config.db_path) as conn:
            registered = devices.devices_for_user(conn, args.user)
            if not registered:
                print("No push devices registered for this user.", file=sys.stderr)
                return 1
            profile = user_profiles.get_profile(config.db_path, args.user, conn=conn)
            badge = push_badge_count(conn, args.user, accounts=accounts_kept_by(conn, config, args.user),
                                     profile=profile or config.users.get(args.user))
        logical = delivery.alert("Istota push test", args.message, badge, thread="test", group="test",
                                 target={"kind": "notification", "link": "/chat"})
        failed = False
        receiver = "the relay" if config.push.delivery == "relay" else "APNs"
        credentials_dir = devices.relay_credentials_dir(config)
        for device in registered:
            if devices.held_for_repair(config.push.delivery, device):
                print(f"Device {device['id']}: relay route expired or revoked; enroll again in the app")
                failed = True
                continue
            if not devices.registration_authorized(config, device):
                print(f"Device {device['id']}: registration authorization expired; register again")
                failed = True
                continue
            label = f"Device {device['id']} (...{device['token'][-6:]}, {device['environment']})"
            try:
                prepared = delivery.build_delivery(config, device, logical, now=time.time(),
                                                   signing_key=signing_key)
            except delivery.DeliveryError as exc:
                with db.get_db(config.db_path) as conn:
                    devices.record_refusal(conn, device, exc.reason)
                print(f"{label}: not sent: {exc.reason}")
                failed = True
                continue
            result = delivery.send_prepared(config, device, prepared)
            with db.get_db(config.db_path) as conn:
                devices.record_result(conn, device["id"], result, credentials_dir=credentials_dir,
                                      kind=prepared.kind)
            outcome = f"accepted by {receiver}" if result.success else f"failed: {result.status} {result.reason}"
            print(f"{label}: {outcome}")
            failed = failed or not result.success
        return int(failed)
    except Exception as exc:
        print(f"Push test failed ({type(exc).__name__}).", file=sys.stderr)
        return 1


#: The most `istota push import-key` reads from stdin; a PEM Ed25519 key is about 120 bytes.
_PUSH_KEY_STDIN_LIMIT = 64 * 1024


def _write_push_signing_key(args, stack_action: str, given=None):
    """Write the push signing key pair, the `given` key or a fresh one; prints its key ID, never the key."""
    from istota.push import envelope

    config = load_config(Path(args.config) if args.config else None)
    path = config.push.signing_key_path.strip()
    if not path:
        print("Set [push] signing_key_path (or ISTOTA_PUSH_SIGNING_KEY_PATH) first.", file=sys.stderr)
        return 1
    try:
        key = envelope.write_signing_key(path, force=args.force, given=given)
    except FileExistsError:
        print(f"A push signing key already exists at {path}; pass --force to replace it.", file=sys.stderr)
        return 1
    except OSError as exc:
        if exc.errno == errno.EROFS:
            stack_command = f"istota-stack push-key {stack_action}" + (" --force" if args.force else "")
            print("Could not write the push signing key: the config directory is read-only here, as it is in "
                  f"the stack's daemon container. On the stack, run `{stack_command}` on "
                  "the VM, or, where the management role manages the stack, its `istota_push` task.",
                  file=sys.stderr)
            return 1
        print(f"Could not write the push signing key ({type(exc).__name__}).", file=sys.stderr)
        return 1
    print(f"Wrote the push signing key to {path} and its public half to {envelope.public_key_path(path)}.")
    print(f"Key ID: {envelope.key_id(key.public_key().public_bytes_raw())}")
    if args.force:
        print("The key was replaced: every enrolled device must re-enroll before it shows private previews again.")
    return 0


def cmd_push_keygen(args):
    """Write a new private push signing key."""
    return _write_push_signing_key(args, "create")


def cmd_push_import_key(args):
    """Write the private push signing key read from stdin: unencrypted PKCS8 PEM, Ed25519 only."""
    from istota.push import envelope

    if sys.stdin.isatty():
        print("Pipe the private push signing key on stdin; it is never read from a terminal or a path.",
              file=sys.stderr)
        return 1
    data = sys.stdin.buffer.read(_PUSH_KEY_STDIN_LIMIT + 1)
    if len(data) > _PUSH_KEY_STDIN_LIMIT:
        print("What came on stdin is too long to be a push signing key; nothing was written.", file=sys.stderr)
        return 1
    try:
        key = envelope.parse_signing_key(data)
    except envelope.KeyFileError as exc:
        print(f"Not imported: {exc}. Nothing was written.", file=sys.stderr)
        return 1
    return _write_push_signing_key(args, "import", given=key)


def cmd_push(args):
    return {"test": cmd_push_test, "keygen": cmd_push_keygen,
            "import-key": cmd_push_import_key}[args.push_action](args)


def cmd_calendar_test(args):
    """Test calendar access."""
    from .skills.calendar import (
        create_event,
        delete_event,
        format_event_for_display,
        get_caldav_client,
        get_today_events,
    )
    from datetime import datetime, timedelta

    config = load_config(Path(args.config) if args.config else None)

    if not config.caldav_url or not config.caldav_username or not config.caldav_password:
        print("Error: CalDAV settings not configured", file=sys.stderr)
        sys.exit(1)

    calendar_url = args.url

    try:
        with get_caldav_client(
            config.caldav_url,
            config.caldav_username,
            config.caldav_password,
        ) as client:
            # Test read access
            print(f"Testing read access to: {calendar_url}")
            try:
                events = get_today_events(client, calendar_url)
                print(f"  Read access: OK ({len(events)} event(s) today)")
                for event in events[:3]:  # Show up to 3 events
                    print(f"    - {format_event_for_display(event)}")
                if len(events) > 3:
                    print(f"    ... and {len(events) - 3} more")
            except Exception as e:
                print(f"  Read access: FAILED - {e}", file=sys.stderr)
                sys.exit(1)

            # Test write access if requested
            if args.test_write:
                print("\nTesting write access...")
                try:
                    # Create a test event
                    now = datetime.now()
                    test_start = now + timedelta(days=30)  # 30 days in future
                    test_end = test_start + timedelta(hours=1)

                    uid = create_event(
                        client,
                        calendar_url,
                        summary="[Istota Test Event - DELETE ME]",
                        start=test_start,
                        end=test_end,
                        description="This is a test event created by istota calendar test --test-write. It should be automatically deleted.",
                    )
                    print(f"  Create event: OK (UID: {uid})")

                    # Delete the test event
                    deleted = delete_event(client, calendar_url, uid)
                    if deleted:
                        print("  Delete event: OK")
                    else:
                        print("  Delete event: FAILED - event not found after creation", file=sys.stderr)
                        sys.exit(1)

                    print("\n  Write access: OK")

                except Exception as e:
                    error_msg = str(e).lower()
                    if "authorization" in error_msg or "forbidden" in error_msg or "403" in error_msg:
                        print("  Write access: DENIED (read-only calendar)")
                    else:
                        print(f"  Write access: FAILED - {e}", file=sys.stderr)
                    sys.exit(1)

    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


def cmd_tasks_file_poll(args):
    """Poll TASKS.md files for new tasks."""
    from .tasks_file_poller import discover_tasks_files, poll_user_tasks_file
    config = load_config(Path(args.config) if args.config else None)

    # Discover TASKS files
    discovered = discover_tasks_files(config)

    if not discovered:
        print("No TASKS.md files found")
        return

    if args.user:
        # Filter to specific user
        discovered = [f for f in discovered if f.owner_id == args.user]
        if not discovered:
            print(f"No TASKS.md file found for user '{args.user}'")
            return

    print(f"Found {len(discovered)} TASKS.md file(s):")
    for tf in discovered:
        print(f"  {tf.file_path} (owner: {tf.owner_id})")

    all_task_ids = []
    for tf in discovered:
        task_ids = poll_user_tasks_file(config, tf.owner_id, tf.file_path)
        all_task_ids.extend(task_ids)

    if all_task_ids:
        print(f"Created {len(all_task_ids)} task(s): {all_task_ids}")
    else:
        print("No new tasks found")


def _load_kv_config(args):
    """Load config for KV commands (shared writes need the admin allowlist)."""
    return load_config(Path(args.config) if args.config else None)


def _get_kv_conn(args):
    """Get a DB connection for KV commands."""
    return db.get_db(_load_kv_config(args).db_path)


def _shared_write_denied(config, user_id) -> bool:
    """Print the standard error envelope + return True when a shared write is
    refused (non-admin identity / blank allowlist). Callers exit non-zero."""
    if config.is_shared_kv_writer(user_id):
        return False
    print(json.dumps({
        "status": "error", "error": "shared KV writes require admin",
    }))
    return True


def cmd_kv_get(args):
    """Get a value from the KV store."""
    with _get_kv_conn(args) as conn:
        if getattr(args, "shared", False):
            result = db.shared_kv_get(conn, args.namespace, args.key)
        else:
            result = db.kv_get(conn, args.user, args.namespace, args.key)
    if result is None:
        print(json.dumps({"status": "not_found"}))
    else:
        print(json.dumps({"status": "ok", "value": json.loads(result["value"])}))


def cmd_kv_set(args):
    """Set a value in the KV store.

    `--value-file` is the operator's way past the same 128 KiB argv cap the
    skill CLI documents. There is no host-path allowlist here: this runs as the
    operator in their own shell, reading a file they can already read, so
    scoping it would only be theatre.
    """
    value_file = getattr(args, "value_file", None)
    if args.value is not None and value_file:
        print(json.dumps({
            "status": "error",
            "message": "pass either a positional value or --value-file, not both",
        }))
        sys.exit(1)
    if args.value is None and not value_file:
        print(json.dumps({
            "status": "error",
            "message": "no value given: pass a JSON value or --value-file <path>",
        }))
        sys.exit(1)
    if value_file:
        try:
            args.value = Path(value_file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            print(json.dumps({
                "status": "error", "message": f"could not read --value-file: {e}",
            }))
            sys.exit(1)

    try:
        json.loads(args.value)
    except json.JSONDecodeError:
        print(json.dumps({"status": "error", "message": "invalid JSON value"}))
        sys.exit(1)
    if getattr(args, "shared", False):
        if _shared_write_denied(_load_kv_config(args), args.user):
            sys.exit(1)
        with _get_kv_conn(args) as conn:
            db.shared_kv_set(conn, args.namespace, args.key, args.value, args.user)
    else:
        with _get_kv_conn(args) as conn:
            db.kv_set(conn, args.user, args.namespace, args.key, args.value)
    print(json.dumps({"status": "ok"}))


def cmd_kv_list(args):
    """List all entries in a namespace.

    Unlike the skill CLI, this defaults to whole values: an operator piping to
    jq wants the entry, not a preview. `--keys-only` / `--max-value-chars` are
    here for the same orienting case, opt-in.
    """
    from istota.skills.kv import render_list_entries

    max_value_chars = getattr(args, "max_value_chars", 0)
    if max_value_chars < 0:
        print(json.dumps({
            "status": "error",
            "error": "--max-value-chars must be >= 0 (0 disables truncation)",
        }))
        sys.exit(1)

    with _get_kv_conn(args) as conn:
        if getattr(args, "shared", False):
            entries = db.shared_kv_list(conn, args.namespace)
        else:
            entries = db.kv_list(conn, args.user, args.namespace)
    truncated = render_list_entries(
        entries,
        keys_only=getattr(args, "keys_only", False),
        max_value_chars=max_value_chars,
    )
    print(json.dumps({
        "status": "ok",
        "count": len(entries),
        "truncated_count": truncated,
        "entries": entries,
    }))


def cmd_kv_delete(args):
    """Delete a key from the KV store."""
    if getattr(args, "shared", False):
        if _shared_write_denied(_load_kv_config(args), args.user):
            sys.exit(1)
        with _get_kv_conn(args) as conn:
            deleted = db.shared_kv_delete(conn, args.namespace, args.key)
    else:
        with _get_kv_conn(args) as conn:
            deleted = db.kv_delete(conn, args.user, args.namespace, args.key)
    if deleted:
        print(json.dumps({"status": "ok", "deleted": True}))
    else:
        print(json.dumps({"status": "not_found"}))


def cmd_kv_namespaces(args):
    """List namespaces for a user."""
    with _get_kv_conn(args) as conn:
        if getattr(args, "shared", False):
            namespaces = db.shared_kv_namespaces(conn)
        else:
            namespaces = db.kv_namespaces(conn, args.user)
    print(json.dumps({"status": "ok", "namespaces": namespaces}))


def cmd_kv_shared_status(args):
    """Report whether a user may write shared KV on this deployment."""
    config = _load_kv_config(args)
    can_write = config.is_shared_kv_writer(args.user)
    print(json.dumps({
        "status": "ok",
        "user_id": args.user,
        "can_write_shared": can_write,
        "admins_configured": bool(config.admin_users),
    }))


def cmd_chat_backfill_history(args):
    """Recover dormant rooms' transcripts from the Talk message cache.

    The web transcript reads the durable `messages` store; rooms whose turns
    were task-retention-deleted before the unified-room-sync migration came out
    empty (their tasks were already GC'd). This folds the surviving
    `talk_messages` copy back into the store. Idempotent — safe to re-run.
    """
    config = load_config(Path(args.config) if args.config else None)
    with db.get_db(config.db_path) as conn:
        if args.token:
            tokens = [args.token]
        else:
            rows = conn.execute(
                "SELECT token FROM rooms WHERE origin = 'talk'"
            ).fetchall()
            tokens = [r["token"] for r in rows]
        total = 0
        per_room = []
        for tok in tokens:
            n = db.backfill_room_messages_from_talk_cache(conn, tok)
            total += n
            if n:
                per_room.append({"token": tok, "inserted": n})
    print(json.dumps({
        "status": "ok", "rooms_scanned": len(tokens),
        "rows_inserted": total, "per_room": per_room,
    }, indent=2))


def cmd_tasks_file_status(args):
    """Show status of TASKS.md file tasks."""
    from .tasks_file_poller import discover_tasks_files, tracked_task_text
    config = load_config(Path(args.config) if args.config else None)

    # Discover and show TASKS files
    print("Discovered TASKS.md files:")
    discovered = discover_tasks_files(config)

    if args.user:
        discovered = [f for f in discovered if f.owner_id == args.user]

    if not discovered:
        print("  (none found)")
    else:
        for tf in discovered:
            user_config = config.get_user(tf.owner_id)
            email_status = "yes" if (user_config and user_config.email_addresses and config.email.enabled) else "no"
            print(f"  {tf.file_path} (owner: {tf.owner_id}, email notifications: {email_status})")

    print()

    # Show tracked tasks from database
    with db.get_db(config.db_path) as conn:
        tasks = db.list_istota_file_tasks(conn, user_id=args.user, limit=args.limit)

    if not tasks:
        print("No tracked TASKS.md tasks")
        return

    print(f"Tracked tasks (most recent {len(tasks)}):")
    for t in tasks:
        text = ' '.join(tracked_task_text(t).split())
        content_preview = text[:40]
        if len(text) > 40:
            content_preview += "..."
        print(f"  [{t.id}] {t.status:12} {t.user_id:15} {content_preview}")


def cmd_nextcloud_capabilities(args):
    """Probe what the configured Nextcloud server supports — the deployment fit-check."""
    from istota.nextcloud import OcsError, capabilities as caps_mod

    config = load_config(Path(args.config) if args.config else None)
    if not config.nextcloud.url:
        print(json.dumps({"status": "error", "error": "Nextcloud is not configured"}, indent=2))
        sys.exit(1)

    try:
        payload = caps_mod.fetch_capabilities(config)
    except OcsError as e:
        print(json.dumps(e.to_envelope(), indent=2))
        sys.exit(1)

    if args.raw:
        print(json.dumps(payload, indent=2, default=str))
        return

    if args.check:
        names = [n.strip() for n in args.check.split(",") if n.strip()]
        checks = caps_mod.evaluate_checks(payload, names)
        for name, ok in checks.items():
            print(f"  [{'ok ' if ok else 'MISSING'}] {name}")
        missing = [n for n, ok in checks.items() if not ok]
        if missing:
            print(f"\nMissing: {', '.join(missing)}")
            sys.exit(1)
        return

    account = {}
    try:
        account = caps_mod.fetch_account(config)
    except OcsError:
        pass
    print(json.dumps(caps_mod.summarize(payload, account), indent=2, default=str))


def cmd_devbox_compose_file(args) -> int:
    """Print the stack's devbox compose file to stdout.

    Stdout, not a path: the config directory is read-only to the daemon, so
    `istota-stack` writes the output on the host. Each user's repos directory is
    created first (as the daemon's uid, through the exec path), because the
    devbox mounts it as a `subpath` of the state, which Docker refuses when it
    does not exist.
    """
    from istota.devbox import compose_file

    # `istota-stack` runs this on a new image before `istota init` has upgraded
    # the database, so it reads only the file; the overlays may refuse there.
    config = load_config(Path(args.config) if args.config else None, apply_db_overlays=False)
    try:
        text = compose_file.render_devbox_compose(config, args.state_dir)
        repos = compose_file.repos_dirs_to_create(config)
    except compose_file.ComposeFileError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    for path in repos:
        try:
            Path(path).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"Error: could not create {path}: {exc}", file=sys.stderr)
            return 1
    sys.stdout.write(text)
    return 0


def cmd_workspace_localize(args) -> int:
    """Copy a mounted workspace to a local tree; see `maintenance/workspace_localize.py`."""
    from istota.maintenance import workspace_localize as wl

    config = load_config(Path(args.config) if args.config else None)
    source = Path(args.source)
    destination = Path(args.destination)

    def refuse(reason: str) -> int:
        print(f"istota workspace localize: REFUSE: {reason}; nothing was written.", file=sys.stderr)
        return wl.EXIT_REFUSED

    if not args.scheduler_stopped and not args.dry_run and not args.check:
        return refuse("pass --scheduler-stopped once daemon, web and whatsapp-baileys are stopped")
    if not config.storage_is_nextcloud:
        return refuse("this config is not mount mode (no [nextcloud] url and workspace_mount_path)")
    if config.workspace_path is None or os.path.realpath(source) != os.path.realpath(config.workspace_path):
        return refuse(f"--from {source} is not the configured workspace {config.workspace_path}")
    try:
        if args.check:
            wl.check_destination(source, destination, resume=args.resume)
            print(f"{source} can be copied to {destination}")
            return wl.EXIT_OK
        report = wl.copy_workspace(
            source, destination, bot_dir_name=config.bot_dir_name,
            dry_run=args.dry_run, resume=args.resume,
        )
    except wl.LocalizeRefused as exc:
        return refuse(str(exc))
    report_path = Path(args.report) if args.report else destination.parent / "workspace-localize-report.json"
    try:
        wl.write_report(report, report_path)
        print(f"report: {report_path}")
    except OSError as exc:
        print(f"istota workspace localize: could not write the report to {report_path}: {exc}", file=sys.stderr)
    for line in report.summary_lines():
        print(line)
    return report.exit_code()


def cmd_workspace_moved_note(args) -> int:
    """`MOVED.md` in each user's bot folder on the tree the workspace moved off."""
    from istota.maintenance import workspace_localize as wl

    config = load_config(Path(args.config) if args.config else None)
    source = Path(args.source)
    if not source.is_dir():
        print(f"istota workspace moved-note: REFUSE: {source} is not a directory", file=sys.stderr)
        return wl.EXIT_REFUSED
    if args.remove:
        notes = wl.remove_notes(source, bot_dir_name=config.bot_dir_name)
        verb = "removed"
    else:
        # The note says edits on this tree no longer reach the bot, which is
        # false for as long as the config still names it.
        if config.workspace_path is not None and os.path.realpath(source) == os.path.realpath(config.workspace_path):
            print(f"istota workspace moved-note: REFUSE: {source} is the configured workspace; "
                  "nothing was written.", file=sys.stderr)
            return wl.EXIT_REFUSED
        notes = wl.write_notes(source, bot_dir_name=config.bot_dir_name, text=wl.default_note(config))
        verb = "wrote"
    print(f"{verb} {wl.NOTE_NAME} for {len(notes.done)} user(s) on {source}")
    for user, reason in notes.failures:
        print(f"{user}: {reason}")
    return wl.EXIT_SKIPPED if notes.failures else wl.EXIT_OK


def cmd_workspace_localize_config(args) -> int:
    """Rewrite config.toml for a local workspace, keeping config.toml.pre-localize."""
    from istota.maintenance import workspace_localize as wl

    target = args.config or os.environ.get("ISTOTA_CONFIG_PATH")
    if not target:
        print("istota workspace localize-config: name the config file with -c (or ISTOTA_CONFIG_PATH).",
              file=sys.stderr)
        return wl.EXIT_REFUSED
    try:
        if args.check:
            text = wl.read_config_text(Path(target))
            if wl.localized_config_text(text, args.workspace, wl.config_owner(Path(target))) is None:
                print(f"{target}: already a local workspace")
            else:
                print(f"{target}: can be moved to {args.workspace}")
            return 0
        changed = wl.localize_config(Path(target), args.workspace)
    except (wl.LocalizeRefused, OSError, UnicodeDecodeError) as exc:
        print(f"istota workspace localize-config: REFUSE: {exc}; nothing was written.", file=sys.stderr)
        return wl.EXIT_REFUSED
    if changed:
        print(f"{target}: workspace_path = {args.workspace!r}, workspace_mount_path removed, "
              f"auto_share_bot_dir = false; the previous file is {target}{wl.PRE_LOCALIZE_SUFFIX}")
    else:
        print(f"{target}: already a local workspace; unchanged")
    return 0


def cmd_memory_purge_program_output(args) -> int:
    """Report, and with --apply delete, indexed skill and command output (ISSUE-987)."""
    from istota.memory.search import purge_program_output

    config = load_config(Path(args.config) if args.config else None)
    with db.get_db(config.db_path) as conn:
        report = purge_program_output(conn, apply=args.apply, samples=args.samples)
    mode = "deleted" if args.apply else "dry run, nothing deleted"
    print(f"istota memory purge-program-output: {mode}")
    for arm, found in report["arms"].items():
        print(f"  {arm}: {found['sources']} sources, {found['chunks']} chunks, "
              f"{found['text_bytes'] / 1048576:.1f} MiB of text")
        for sample in found["samples"]:
            print(f"    {sample['namespace']} {sample['source_id']}: {sample['head']}")
    print(f"  total: {report['sources']} sources, {report['chunks']} chunks, "
          f"{report['text_bytes'] / 1048576:.1f} MiB of text")
    if args.apply:
        print(f"  deleted {report['deleted_chunks']} chunks; the file shrinks only after "
              "`istota memory compact --apply`")
    else:
        print("  run again with --apply to delete them")
    return 0


def _path_and_bytes(text: str) -> tuple[str, int]:
    """One ``--limit`` or ``--allowance`` of `istota traffic try-limits`."""
    path, _, value = text.partition("=")
    try:
        return path, int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not PATH=BYTES") from None


def cmd_traffic(args) -> int:
    """What other limits would have found in the record of traffic (#1638). Writes nothing."""
    from .outbound import trial

    try:
        limits = trial.limits_with(
            limit=dict(args.limit), allowance=dict(args.allowance),
            refusals=args.refusals, hosts=args.hosts,
        )
    except trial.ValueRefused as exc:
        print(f"istota traffic try-limits: {exc}", file=sys.stderr)
        return 2
    config = load_config(Path(args.config) if args.config else None)
    if not config.db_path.exists():
        print("Error: DB not found; run `istota init` first", file=sys.stderr)
        return 1
    with closing(connect_read_only(config.db_path)) as conn:
        found = trial.run(conn, limits)
    if args.json:
        print(json.dumps(asdict(found), indent=2))
    else:
        print("\n".join(trial.describe(found)))
    return 0


def cmd_memory_compact(args) -> int:
    """Report the dead space of the database that holds the memory index; give it back with --apply."""
    from istota.memory import compact

    def refused(reason) -> int:
        print(f"istota memory compact: REFUSE: {reason}; nothing was written.", file=sys.stderr)
        return compact.EXIT_REFUSED

    def show(found) -> None:
        for line in compact.describe(found):
            print(f"  {line}")

    config = load_config(Path(args.config) if args.config else None)
    db_path = Path(config.db_path).resolve()
    try:
        found = compact.report(db_path)
        reason = compact.refusal(found)
        if args.apply and reason:
            return refused(reason)
        print(f"istota memory compact: {'before' if args.apply else 'report, nothing was written'}")
        show(found)
        if not args.apply:
            if compact.little_to_gain(found):
                print("  there is little to give back")
            print(f"  --apply would be refused now: {reason}" if reason
                  else "  run again with --apply to give the empty space back")
            return 0
        print("compacting; this can take a few minutes", flush=True)
        compact.apply(db_path)
        print("istota memory compact: after")
        show(compact.report(db_path))
    except compact.CompactRefused as exc:
        return refused(exc)
    except compact.FAILURES as exc:
        print(f"istota memory compact: ERROR: {compact.failure_line(exc)}", file=sys.stderr)
        return compact.EXIT_FAILED
    return 0


def cmd_memory_review_facts(args) -> int:
    """Write a plan of old facts to end, or end what a person left in one (#1634)."""
    config = load_config(Path(args.config) if args.config else None)
    if args.user not in config.users:
        print(f"istota memory review-facts: no user {args.user!r}", file=sys.stderr)
        return 1
    if args.limit is not None and (args.apply or args.limit < 1):
        print("istota memory review-facts: --limit takes a number from 1 and goes with --plan",
              file=sys.stderr)
        return 2
    if args.apply:
        return _apply_facts_plan(config, args.user, args.apply)
    return _plan_facts_review(config, args.user, args.plan, args.limit)


def _plan_facts_review(config, user_id: str, path: str, limit: int | None) -> int:
    from istota.memory import fact_review

    def stopped(why: str) -> int:
        print(f"istota memory review-facts: {why}", file=sys.stderr)
        return 1

    proposals: list = []
    seen = 0
    with db.get_db(config.db_path) as conn:
        due = fact_review.due_facts(conn, user_id, again=True)[:limit]
        if not due:
            print("No fact is due for review. No plan was written.")
            return 0
        try:
            out = fact_review.create_plan_file(path)
        except FileExistsError:
            return stopped(f"{path} exists already. Name a new file.")
        except OSError as exc:
            return stopped(f"cannot create {path}: {exc.strerror}")
        failure = None
        with out:
            try:
                while seen < len(due):
                    batch = due[seen:seen + fact_review.REVIEW_BATCH]
                    plan = fact_review.plan_review(config, conn, user_id, facts=batch)
                    if not plan.answered:
                        failure = "the model gave no usable answer; `istota doctor` or the log may say why"
                        break
                    proposals += plan.proposals
                    fact_review.write_plan(out, proposals)
                    seen += len(batch)
                    print(f"looked at {seen} of {len(due)} facts", flush=True)
            except KeyboardInterrupt:
                failure = "interrupted"
            except Exception as exc:  # noqa: BLE001 - the type alone: a message may quote a fact
                failure = f"stopped by an error ({type(exc).__name__})"
    if failure and not seen:
        os.unlink(path)
        return stopped(f"{failure}. No plan was written.")
    if failure:
        return stopped(
            f"{failure}. {path} covers the first {seen} of {len(due)} facts and can be "
            "applied. After that, make a new plan with another file name for the rest."
        )
    print(f"{len(proposals)} to end, in {path}. No fact was changed.")
    if proposals:
        print('Read the file, set "apply" to false where a fact should stay, and run '
              f"this again with --apply {path}. It holds personal facts: delete it afterwards.")
    return 0


def _apply_facts_plan(config, user_id: str, path: str) -> int:
    from istota.memory import fact_review

    def refused(why: str) -> int:
        print(f"istota memory review-facts: {why}. Nothing was changed.", file=sys.stderr)
        return 1

    try:
        entries = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        return refused(f"cannot read {path}: {exc.strerror}")
    except (ValueError, RecursionError):
        return refused(f"{path} is not valid JSON")
    if not isinstance(entries, list):
        return refused(f"{path} is not a plan: it has to be a list")
    try:
        with db.get_db(config.db_path) as conn:
            ended, skipped = fact_review.apply_entries(conn, user_id, entries)
    except KeyboardInterrupt:
        return refused("interrupted")
    except Exception as exc:  # noqa: BLE001 - the type alone: a message may quote a fact
        return refused(f"stopped by an error ({type(exc).__name__})")
    for line in skipped:
        print(f"skipped {line}")
    print(f"{len(ended)} {'fact' if len(ended) == 1 else 'facts'} ended, {len(skipped)} skipped")
    return 0


def cmd_workspace_reindex(args) -> int:
    """Reindex memory files on the current workspace and drop rows under the old root."""
    from istota.maintenance import workspace_localize as wl

    config = load_config(Path(args.config) if args.config else None)
    try:
        with db.get_db(config.db_path) as conn:
            stats = wl.reindex_moved_workspace(conn, config, args.forget_root)
    except (wl.LocalizeRefused, ValueError) as exc:
        print(f"istota workspace reindex: REFUSE: {exc}", file=sys.stderr)
        return wl.EXIT_REFUSED
    if stats["files_skipped"]:
        print(
            f"istota workspace reindex: ERROR: {stats['files_skipped']}. Rows under "
            f"{args.forget_root} are gone and some files are not indexed. Run it again once "
            "the workspace can be read.",
            file=sys.stderr,
        )
        return wl.EXIT_IO
    print(
        f"reindexed {stats['users']} user(s): {stats['chunks']} chunks, "
        f"{stats['playbook_chunks']} playbook chunks; removed {stats['removed']} rows under {args.forget_root}"
    )
    return 0


def cmd_nextcloud_provision_rooms(args):
    """Create the user's default Talk rooms and seed their channel tokens.

    The bare-metal counterpart to what `docker/istota/entrypoint.sh` does for a
    Docker install (ISSUE-115). Idempotent, and prints a `STATE:` line so the
    Ansible role can report `changed` off it the way `user ensure` does.
    """
    from istota.rooms import provision as provision_rooms_mod

    config = load_config(Path(args.config) if args.config else None)
    nc = config.nextcloud
    if not nc.url or not nc.username or not nc.app_password:
        print(
            "Error: Nextcloud is not configured (need url, username and app_password)",
            file=sys.stderr,
        )
        sys.exit(1)

    db_path = Path(config.db_path)
    if not args.no_seed and not db_path.exists():
        print(f"Error: DB not found at {db_path}; run `istota init` first", file=sys.stderr)
        sys.exit(1)

    # `--adopt NAME=TOKEN` records a token for a room that already exists and
    # exits. It is the repair path for an install upgraded past ISSUE-342 with
    # a duplicate already on it: the record starts empty, so the first run after
    # the upgrade still matches by name — and for the room that *caused* the
    # report, the name no longer matches anything. Without this the only way to
    # point the record at the room you kept is to rename it back to `general`
    # for one deploy and then rename it again, which is the user undoing the
    # thing they wanted. Talk is not contacted; a wrong token simply falls back
    # to name matching on the next run.
    if args.adopt:
        adopted: list = []
        for pair in args.adopt:
            name, sep, token = pair.partition("=")
            name, token = name.strip(), token.strip()
            if not sep or not name or not token:
                print(
                    f"Error: --adopt takes NAME=TOKEN, got {pair!r}", file=sys.stderr,
                )
                sys.exit(1)
            adopted.append(
                provision_rooms_mod.ProvisionedRoom(
                    name=name, token=token, created=False, invited=False,
                )
            )
        if not provision_rooms_mod.record_provisioned_rooms(
            db_path, args.user, adopted,
        ):
            print(
                f"Error: could not record room tokens for {args.user!r}; "
                "see the log for the cause.",
                file=sys.stderr,
            )
            sys.exit(1)
        for room in adopted:
            print(f"  recorded {room.name} = {room.token}")
        print("STATE: updated")
        return

    names = tuple(args.room) if args.room else provision_rooms_mod.DEFAULT_ROOMS
    # Don't mint a `logs` room beside the hand-made one an operator pinned in
    # inventory; `user ensure` has already written that token by now.
    if not args.no_seed and not args.reseed:
        provision_rooms_mod.settle_set_channels(db_path, args.user)
        names = provision_rooms_mod.pending_channel_rooms(db_path, args.user, names)
    if not names:
        print(f"Talk rooms for {args.user!r}: all channels already configured.")
        print("STATE: noop")
        return

    try:
        run = provision_rooms_mod.provision_and_record(
            config, args.user, names, seed=not args.no_seed, force_seed=args.reseed,
        )
    except Exception as e:
        # An httpx timeout has no text.
        reason = str(e) or type(e).__name__
        print(f"Error: could not provision Talk rooms for {args.user!r}: {reason}", file=sys.stderr)
        sys.exit(1)
    rooms, seeded, seed_state = run.rooms, run.seeded, run.seed_state

    # A lost record is not a broken deploy — the next run falls back to matching
    # by name, which is what every install did before the record existed — so
    # this warns rather than exiting. It still has to be visible: silently
    # reverting to name matching is the bug.
    if not run.recorded:
        print(
            f"Warning: could not record the room tokens for {args.user!r}. The "
            "rooms exist, but a later rename may produce a duplicate until this "
            "is fixed; see the log for the cause.",
            file=sys.stderr,
        )

    # A re-invite counts as `updated` whichever way it went: it either added a
    # participant, or it failed and the operator needs the play to say so.
    if any(r.created for r in rooms):
        state = "created"
    elif seed_state != "noop" or any(r.adopted or r.reinvited for r in rooms):
        state = "updated"
    else:
        state = "noop"

    if args.json:
        print(json.dumps({
            "user": args.user,
            "rooms": [
                {
                    "name": r.name, "token": r.token, "created": r.created,
                    "invited": r.invited, "adopted": r.adopted,
                    "reinvited": r.reinvited, "absent": r.absent,
                    "invite_failed": r.invite_failed,
                }
                for r in rooms
            ],
            "seeded": seeded,
            "state": state,
        }, indent=2))
    else:
        print(f"Talk rooms for {args.user!r}:")
        for room in rooms:
            if room.created:
                note = "created"
            elif room.adopted:
                note = "adopted"
            elif room.reinvited:
                note = "re-invited"
            else:
                note = "existing"
            # Not a failure — leaving a room is allowed, and the deploy must not
            # fail on it — but it is also where a room stranded by an invite
            # that failed before ISSUE-408 recorded outcomes ends up. Saying
            # `existing` for both would hide the unreadable one.
            if room.absent:
                note += ", user not a member"
            if room.invite_failed:
                note += ", invite FAILED"
            print(f"  {room.name}: {room.token} ({note})")
        for field, token in sorted(seeded.items()):
            print(f"  seeded {field} = {token}")

    # A room the user was never added to is one they cannot read, so say so
    # loudly. The next run retries that room rather than making another one —
    # because this run recorded the failure (ISSUE-408) — but a persistent
    # failure needs an operator. The predicate is `ProvisionedRoom.invite_failed`
    # rather than a copy of it, since the same fact is what the record stores
    # and what authorizes that retry; two spellings could disagree about which
    # rooms are stranded and which get another attempt.
    stranded = [r.name for r in rooms if r.invite_failed]
    if stranded:
        print(
            f"Warning: could not add {args.user!r} to: {', '.join(stranded)}. "
            "Check that the bot account may add participants and that the user exists.",
            file=sys.stderr,
        )
    print(f"STATE: {state}")


# --- bot-icon ---------------------------------------------------------------
#
# The headless counterpart to the admin page's upload control: one icon for the
# deployment, in the `bot_avatar` table. Three verbs, in `cli.py` rather than a
# module of their own, because that is what every small group here does —
# `chat`, `nextcloud`, `kv`, `calendar` and `experimental` are all inline, and
# only `money` and `briefings` are large enough to have earned a file.
#
# Idempotent by hash and reporting `STATE: created|updated|noop`, matching
# `user ensure` and `nextcloud provision-rooms`, so an Ansible play can call it
# on every deploy and compute `changed_when` from stdout.


def _bot_icon_die(exc: sqlite3.Error) -> None:
    """A database that cannot answer, reported the way every other refusal is.

    `docs/reference/cli/istota.md` sells `set` as the thing an Ansible play runs on
    every deploy, so the ordering of "code lands, play runs, migrations run"
    decides whether a database predating the `bot_avatar` table gives the play a
    clean refusal or a Python traceback out of `main()`.
    """
    print(
        f"Error: could not read the bot icon table: {exc}. "
        "Run `istota init` to apply pending migrations.",
        file=sys.stderr,
    )
    sys.exit(1)


def _bot_icon_max_bytes(config) -> int:
    """The decode cap for an operator-supplied file.

    `web.max_avatar_kb = 0` switches the *upload endpoint* off — a statement
    about an unauthenticated network body. This reads a local file as the
    operator, in their own shell, so it falls back to the shipped default
    rather than refusing everything.
    """
    from istota.config import WebConfig

    return (config.web.max_avatar_kb or WebConfig.max_avatar_kb) * 1024


def cmd_bot_icon_set(args):
    """Store an image file as the deployment's bot icon."""
    from istota.webui import avatars

    config = load_config(Path(args.config) if args.config else None)
    path = Path(args.path)
    try:
        raw = path.read_bytes()
    except OSError as e:
        print(f"Error: could not read {path}: {e}", file=sys.stderr)
        sys.exit(1)

    try:
        image, digest = avatars.normalize(
            raw, declared_format=None, max_bytes=_bot_icon_max_bytes(config),
            config=config,
        )
    except avatars.AvatarError as e:
        print(f"Error: {e.message}", file=sys.stderr)
        sys.exit(1)

    try:
        with db.get_db(config.db_path) as conn:
            current = avatars.bot_avatar_hash(conn)
            if current == digest:
                state = "noop"
            else:
                state = "updated" if current else "created"
                avatars.put_bot_avatar(conn, image=image, content_hash=digest)
    except sqlite3.Error as e:
        _bot_icon_die(e)

    print(f"  mime:  {avatars.NORMALIZED_MIME}")
    print(f"  bytes: {len(image)}")
    print(f"  hash:  {digest}")
    print(f"STATE: {state}")


def cmd_bot_icon_clear(args):
    """Remove the bot icon. The web UI reverts to the Istota logo."""
    from istota.webui import avatars

    config = load_config(Path(args.config) if args.config else None)
    try:
        with db.get_db(config.db_path) as conn:
            deleted = avatars.delete_bot_avatar(conn)
    except sqlite3.Error as e:
        _bot_icon_die(e)
    print(f"STATE: {'updated' if deleted else 'noop'}")


def cmd_bot_icon_show(args):
    """Report what is stored — never the bytes."""
    from istota.webui import avatars

    config = load_config(Path(args.config) if args.config else None)
    try:
        with db.get_db(config.db_path) as conn:
            icon = avatars.get_bot_avatar(conn)
    except sqlite3.Error as e:
        _bot_icon_die(e)
    if icon is None:
        print("No bot icon set. The web UI shows the Istota logo.")
        return
    print("Bot icon:")
    print(f"  mime:       {icon.mime}")
    print(f"  bytes:      {len(icon.image)}")
    print(f"  hash:       {icon.content_hash}")
    print(f"  updated_at: {icon.updated_at}")


def cmd_experimental_list(args):
    """List known experimental feature flags with current on/off status."""
    from istota.experimental import KNOWN_FEATURES
    config = load_config(Path(args.config) if args.config else None)
    enabled = set(config.experimental.features)
    rows = []
    width = max((len(name) for name in KNOWN_FEATURES), default=0)
    for name, desc in sorted(KNOWN_FEATURES.items()):
        status = "on " if name in enabled else "off"
        rows.append(f"  [{status}] {name.ljust(width)}  {desc}")
    if not rows:
        print("(no experimental features registered)")
        return
    print("Experimental features:")
    print("\n".join(rows))
    unknown = sorted(enabled - set(KNOWN_FEATURES))
    if unknown:
        print()
        print("Configured but unknown (typo or stale flag):")
        for name in unknown:
            print(f"  {name}")


# --------------------------------------------------------------------------
# session — the native brain's per-attempt transcripts
# --------------------------------------------------------------------------
#
# The parsing lives in `session/session_log_read.py`, not here: the `tasks
# transcript` skill verb reads the same files with the same rules, and a second
# copy in this file is how the two would start disagreeing about what a
# transcript says. What belongs here is the *rendering* — these four commands
# are for a person at a terminal, so thinking is shown by default and tool
# output is printed plainly. The skill verb renders the same data for a model,
# wrapped in untrusted-content delimiters, which is a different job.

_SESSION_RULE = "─" * 60


def _session_root(args):
    """The resolved log directory, and the config it came from.

    Also the one place every session command passes through, which is why the
    stdout guard is here. These four print transcript content — arbitrary tool
    output, in whatever language the run was in — and the reader decodes with
    ``errors="replace"``, whose own U+FFFD output is not ASCII either. On a
    single-byte locale (`LC_ALL=en_US.ISO8859-1`; `LC_ALL=C` is safe, PEP 538
    coerces it) printing any of that raises `UnicodeEncodeError` and turns a
    readable transcript into a traceback. `repos_relocate.py` sets the precedent
    and states the reason in the same words.
    """
    from .session.session_log import resolve_session_log_dir

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError, OSError):
            # A stream somebody replaced with something that is not a
            # TextIOWrapper — a test's capture buffer, a pipe wrapper. Nothing
            # to configure, and nothing here is worth failing a command over.
            pass

    config = load_config(Path(args.config) if args.config else None)
    root = resolve_session_log_dir(config.db_path, config.brain.native.session_log.dir)
    return config, Path(root)


def _fmt_bytes(size) -> str:
    value = float(size or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _fmt_mtime(mtime) -> str:
    import datetime as _dt

    if not mtime:
        return "-"
    return _dt.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")


def _resolve_session_target(root: Path, target: str, attempt=None):
    """A path or a bare task id to one file, or ``None`` with a printed reason.

    A bare task id is what the file-name convention is for: glob
    ``*_task-{id}-*.jsonl`` across every user directory. Newest first, so with
    no ``--attempt`` the most recent attempt is what a bare id means.

    A path is tried first, and a target that is *both* a path in the working
    directory and a valid task id falls through to the id when the file turns
    out not to be a transcript. Without that, a directory named ``4471`` in
    whatever shell the operator is standing in silently shadows task 4471 and
    the failure names the wrong problem.
    """
    from .session import session_log_read as slr

    try:
        candidate = Path(target).expanduser()
    except (RuntimeError, OSError):
        # `~nosuchuser/x` — pathlib raises where `os.path.expanduser` hands the
        # string back unchanged. Not a path, then; try the id.
        candidate = None
    task_id = None
    try:
        task_id = int(str(target).strip())
    except (TypeError, ValueError):
        pass

    if candidate is not None and candidate.exists():
        if task_id is None or slr.read_header(candidate) is not None:
            return candidate

    if task_id is None:
        print(f"No such file: {target}", file=sys.stderr)
        return None

    found = slr.find_all_logs(root, task_id=task_id)
    if attempt is not None:
        found = [
            p for p in found
            if (slr.parse_log_name(p.name) or {}).get("attempt") == attempt
        ]
    if not found:
        # `is not None`, not truthiness: attempts are 1-based, so `--attempt 0`
        # matches nothing and reporting "no log for task N" would name a
        # different problem from the one the operator has.
        where = f"task {task_id}"
        if attempt is not None:
            where += f" attempt {attempt}"
        print(f"No session log for {where} under {root}", file=sys.stderr)
        return None
    return found[0]


def cmd_session_list(args):
    """List session logs, newest first."""
    from .session import session_log_read as slr

    _config, root = _session_root(args)
    # `is None`, not truthiness. `find_logs`' whole contract is that a falsy user
    # id finds nothing rather than quietly widening to every user, and branching
    # on truthiness here reaches around it: `-u ""` listed the whole tree. It
    # does not matter much for an operator already holding the tree — it matters
    # because this is the first caller and the pattern the skill verb will be
    # written against, and there the falsy value is `ISTOTA_USER_ID` unset.
    if args.user is not None:
        paths = slr.find_logs(root, args.user, task_id=args.task)
    else:
        paths = slr.find_all_logs(root, task_id=args.task)
    if not paths:
        print(f"No session logs under {root}")
        return

    limit = args.limit if args.limit and args.limit > 0 else len(paths)
    print(f"{root}  ({len(paths)} file(s))")
    for path in paths[:limit]:
        row = slr.summarize(path)
        task = row["task_id"] if row["task_id"] is not None else "?"
        attempt = row["attempt"] if row["attempt"] is not None else "?"
        if not row["readable"]:
            state = f"unreadable ({row['reason']})"
        elif row["complete"]:
            turns = "" if row["turns"] is None else f" {row['turns']} turns"
            mark = "" if row["success"] else " FAILED"
            state = f"{row['stop_reason']}{mark}{turns}"
        else:
            # Not the same thing as a failure: the file has no terminal record,
            # so the run is still going or the daemon died under it.
            state = "interrupted (no result record)"
        print(
            f"  {_fmt_mtime(row['mtime'])}  {row['user_id']:<12} "
            f"task {task}-{attempt}  {_fmt_bytes(row['size']):>9}  {state}"
        )
        print(f"      {row['name']}")
        _print_identity_disagreements(row)


def _print_identity_disagreements(row: dict, indent: str = "      ") -> None:
    """Say when a file's header disagrees with where and what it is filed as.

    All three identity fields shown are the name's and the directory's, because
    those are what every lookup filters on — so a header claiming otherwise is a
    file that did not come from where it sits, and believing it would print a
    row the finder cannot resolve. Reporting it is not decoration: taking the
    header's `task_id` made `list --task 5000` print "task 4471", after which
    `show 4471` found nothing.
    """
    for key, label in (
        ("header_user_id", "user"),
        ("header_task_id", "task"),
        ("header_attempt", "attempt"),
    ):
        claimed = row.get(key)
        if claimed in (None, ""):
            continue
        actual = row.get(key.replace("header_", "", 1))
        print(f"{indent}! header claims {label} {claimed} — filed as {actual}")


def _print_session_header(header: dict, path: Path, row: dict) -> None:
    print(f"Session {header.get('session_id', '')}")
    # The identity line comes off `row`, not off `header`, for the reason
    # `_print_identity_disagreements` states: the name and the directory are
    # what every lookup filters on, so they are what an operator has to be shown.
    # Printing the header's here while `list` printed the name's would have the
    # two commands disagree about the same file.
    print(
        f"  task {row['task_id']} attempt {row['attempt']} "
        f"user {row['user_id']} source {header.get('source_type') or '-'}"
    )
    # `is_fallback` comes off `row`, which is where the tri-state lives: a file
    # written before the field existed says nothing, and printing `fallback=no`
    # for it would answer a question the run never answered. Printed only when
    # the file does say — and the affirmative is what an operator is looking
    # for, since it names which of a rerouted attempt's two `task_usage` rows
    # this transcript's spend is in (ISSUE-378).
    fallback = row.get("is_fallback")
    fallback_note = "" if fallback is None else f" fallback={'yes' if fallback else 'no'}"
    print(
        f"  brain={header.get('brain') or '-'} model={header.get('model') or '-'} "
        f"effort={header.get('effort') or '-'} "
        f"host={header.get('base_url_host') or '-'}{fallback_note}"
    )
    print(f"  started {header.get('ts', '-')}")
    print(f"  file {path} ({_fmt_bytes(row['size'])})")
    _print_identity_disagreements(row, indent="  ")


def _print_blocks(blocks, indent="    ") -> None:
    # `isinstance`, not `or []`: the content list comes out of `json.loads` and
    # its type is whatever was on the line. A scalar there was a `TypeError` out
    # of `session show` on a damaged or foreign file, which is the case this
    # command exists to be usable on.
    if not isinstance(blocks, list):
        if blocks is not None:
            print(_indent(f"[unreadable content: {type(blocks).__name__}]", indent))
        return
    for block in blocks:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            print(_indent(block.get("text", ""), indent))
        elif kind == "thinking":
            print(_indent("[thinking] " + (block.get("thinking") or ""), indent))
        elif kind == "tool_call":
            print(
                _indent(
                    f"[tool_call {block.get('name')} {block.get('id')}] "
                    f"{json.dumps(block.get('arguments'), ensure_ascii=False)}",
                    indent,
                )
            )
        elif kind == "image":
            print(
                _indent(
                    f"[image {block.get('display_name') or ''} "
                    f"{block.get('media_type') or ''} {block.get('bytes')} bytes]",
                    indent,
                )
            )
        else:
            print(_indent(json.dumps(block, ensure_ascii=False), indent))
        if block.get("truncated"):
            print(_indent(f"… [capped from {block.get('chars_total')} chars]", indent))


def _indent(text, prefix) -> str:
    return "\n".join(prefix + line for line in str(text).splitlines()) or prefix


def _print_record(record) -> None:
    """One conversation record, in the place the run put it.

    A ``message`` is the common case; the other four are mid-run events, and
    printing them **here rather than as a summary at the end** is the whole
    point. A steer and a nudge are injections, so a transcript that omits them
    shows a user turn arriving in the middle of an agent loop with nothing
    saying where it came from — an operator then reads a steered run as one the
    model wandered into, or attributes to the user a sentence the turn-budget
    nudge wrote. Position carries the same weight for the other two: a
    compaction explains why the model forgot something, and *which two turns it
    landed between* is the fact, not that it happened.
    """
    kind = record.get("type")
    stamp = record.get("ts", "")
    if kind == "message":
        message = record.get("message")
        if not isinstance(message, dict):
            print(f"{stamp}  message (unreadable: {type(message).__name__})")
            return
        role = message.get("role", "?")
        if role == "assistant":
            head = f"assistant ({message.get('stop_reason') or '-'})"
        elif role == "tool_result":
            state = "error" if message.get("is_error") else "ok"
            head = f"tool_result {message.get('tool_name') or '?'} ({state})"
        else:
            head = role
        print(f"{stamp}  {head}")
        _print_blocks(message.get("content"))
    elif kind == "steer":
        # Labelled as an injection rather than as a user message, because that
        # is what distinguishes it from the turn it is about to become.
        print(f"{stamp}  steer (injected mid-run)")
        print(_indent(record.get("text") or "", "    "))
    elif kind == "nudge":
        # The framework talking to the model about its own turn budget, not the
        # user. `remaining` is the number the notice leads with.
        print(
            f"{stamp}  nudge ({record.get('phase') or '-'}): "
            f"{record.get('remaining')} of {record.get('max_turns')} turns remaining"
        )
    elif kind == "compaction":
        print(
            f"{stamp}  compaction ({record.get('trigger') or '-'}): dropped "
            f"{record.get('messages_dropped')} messages"
        )
        summary = record.get("summary")
        if summary:
            print(_indent(summary, "    "))
    elif kind == "error":
        print(f"{stamp}  error: {record.get('kind')}: {record.get('message')}")
    elif kind == "serialization_error":
        # A record the writer could not serialize. Shown in place because the
        # only thing it says is "something is missing here", which is a claim
        # about a position in the run.
        print(
            f"{stamp}  serialization error: a {record.get('record_type') or '?'} "
            f"record was lost ({record.get('error')})"
        )
    else:
        print(f"{stamp}  {kind}")


def cmd_session_show(args):
    """Render one session log as readable text."""
    from .session import session_log_read as slr

    _config, root = _session_root(args)
    path = _resolve_session_target(root, args.target, args.attempt)
    if path is None:
        return 1

    row = slr.summarize(path)
    digest = slr.digest(path)
    if not digest["ok"]:
        # Unreadable, not partially rendered: a file whose line 1 is not a
        # header is not a transcript, and guessing at the rest of it is how
        # somebody else's JSONL gets presented as this task's run.
        print(f"{path}: {digest['reason']}", file=sys.stderr)
        return 1

    _print_session_header(digest["header"], path, row)

    out = slr.excerpt(
        path,
        thinking=not args.no_thinking,
        # `--full` turns off the reader's display cap. That is a different cap
        # from the writer's: the file already holds head-and-tail-truncated
        # blocks, and nothing here can put back what was never written.
        max_chars=0 if args.full else args.max_chars,
    )
    if not out["ok"]:
        # `digest` and `excerpt` are two reads of one path and the retention
        # sweep unlinks under this root on the scheduler's interval, so the file
        # can go between them. Discarding the reason rendered a header, a result
        # summary and no conversation at all, exit 0 — a complete-looking run
        # with nothing in it.
        print(f"{path}: {out['reason']}", file=sys.stderr)
        return 1
    context = digest.get("context")
    if context:
        print(f"\n{_SESSION_RULE}")
        print(
            f"context  tools: {', '.join(context['tools']) or '-'}  "
            f"system prompt: {context['system_prompt_chars']} chars"
            + (f" from {context['system_prompt_source']}"
               if context["system_prompt_source"] else "")
        )

    for record in out["records"]:
        print(f"\n{_SESSION_RULE}")
        _print_record(record)

    print(f"\n{_SESSION_RULE}")
    result = digest["result"]
    if result is None:
        print("no result record — interrupted run")
    else:
        print(
            f"result: {result['stop_reason']} "
            f"({'success' if result['success'] else 'failed'}), "
            f"{result['turns']} turns, {result['duration_ms']} ms"
        )
        print(_indent(result["result_text_preview"], "  "))

    notes = []
    if out["truncated"]:
        notes.append(
            f"display capped: {out['records_returned']} of {out['records_total']} "
            f"records shown (--full for all)"
        )
        # The mid-run events are rendered in place, so a cut display can drop
        # the compaction or the error that explains the whole run. Counting them
        # from the digest — which reads the file whole — is what keeps the cut
        # from being a silent one.
        held = [
            (len(digest["compactions"]), "compaction"),
            (len(digest["errors"]), "error"),
            (digest["steers"], "steer"),
            (digest["nudges"], "nudge"),
        ]
        present = [f"{count} {label}" for count, label in held if count]
        if present:
            notes.append("this run also holds " + ", ".join(present) + " record(s)")
    if digest["serialization_errors"]:
        notes.append(
            f"{digest['serialization_errors']} record(s) the writer could not "
            "serialize"
        )
    if digest["malformed"]:
        notes.append(f"{digest['malformed']} malformed line(s) skipped")
    if digest["partial_tail"]:
        notes.append("trailing partial line skipped (session still being written)")
    if digest["unreadable"]:
        # The read died partway through — the file went, or the mount did. What
        # was rendered above is a prefix of the run, and saying nothing here
        # would present it as the whole of it.
        notes.append(
            f"the read stopped early ({digest['unreadable']}) — "
            "what is shown above is a prefix of the run, not all of it"
        )
    for note in notes:
        print(f"note: {note}")
    return None


def cmd_session_tail(args):
    """Print the end of a session log, and by default follow it.

    The reader is deliberately not used here. `tail` prints raw JSONL lines and
    follows by byte offset, so it works on bytes throughout; parsing each line
    only to re-serialize it would spend the whole file's decode cost to print
    what was already there, and would put a *second* rule for what a partial
    trailing line is beside the one the offset arithmetic already implements.
    """
    import time as _time

    _config, root = _session_root(args)
    path = _resolve_session_target(root, args.target, args.attempt)
    if path is None:
        return 1

    # One binary read produces both the records to print and the offset to
    # resume from, and they have to come from the same read. Taking the offset
    # from a fresh `getsize` after a separate `read_records` pass is wrong twice
    # over, and both were measured. `read_records` stops *before* an
    # unterminated trailing line, by contract — a live session always has one —
    # so an offset past it makes the follow loop print that record's tail as
    # though it were a whole line, which is the very thing the non-follow half
    # refuses to do. And any record the writer completes between the end of the
    # read and the `getsize` sits below the offset and is never printed by
    # either half.
    complete, offset = _read_complete_lines(path)
    if complete is None:
        return 1
    lines = [line for line in complete.split(b"\n") if line.strip()]
    for line in lines[-args.lines:] if args.lines > 0 else lines:
        print(line.decode("utf-8", "replace"))
    if args.no_follow:
        return None

    polls = 0
    try:
        while args.poll_limit is None or polls < args.poll_limit:
            polls += 1
            try:
                size = os.path.getsize(path)
            except (OSError, ValueError) as exc:
                # Almost always the retention sweep unlinking underneath. The
                # sibling branch below says so when the file merely shrank;
                # breaking out in silence here returned 0 with nothing printed,
                # which to a script and to an operator is indistinguishable from
                # the session having ended normally.
                print(f"{path}: {exc}", file=sys.stderr)
                return 1
            if size < offset:
                # Shorter than what we have already read: the file was replaced
                # or truncated under us — the retention sweep unlinks under this
                # root on the scheduler's interval. Say so and start over rather
                # than waiting silently for a size that will never come back.
                print("note: file truncated or replaced — following from the start")
                offset = 0
                continue
            if size > offset:
                with open(path, "rb") as handle:
                    handle.seek(offset)
                    chunk = handle.read()
                body, newline, _partial = chunk.rpartition(b"\n")
                if newline:
                    for line in body.split(b"\n"):
                        text = line.decode("utf-8", "replace").strip()
                        if text:
                            print(text)
                    offset += len(body) + 1
            _time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    return None


def _read_complete_lines(path):
    """``(bytes up to the last newline, byte offset just past it)``.

    Binary, so the offset is the byte count a later `seek` needs: decoding first
    and measuring the text drifts the moment a replacement character stands in
    for a multi-byte sequence, and a drifted offset prints fragments. ``(None,
    0)`` when the file cannot be read at all.
    """
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except (OSError, ValueError) as exc:
        print(f"{path}: {exc}", file=sys.stderr)
        return None, 0
    cut = data.rfind(b"\n")
    if cut < 0:
        return b"", 0
    return data[:cut], cut + 1


def cmd_session_stats(args):
    """Count and size the session logs, split by user."""
    import time as _time

    from .session import session_log_read as slr

    config, root = _session_root(args)
    since = None
    if args.days and args.days > 0:
        since = _time.time() - args.days * 86400.0
    stats = slr.tree_stats(root, since=since)

    window = f" in the last {args.days} day(s)" if since else ""
    print(f"{root}")
    print(f"  {stats.files} file(s), {_fmt_bytes(stats.bytes)}{window}")
    ceiling = config.brain.native.session_log.max_total_gb
    if ceiling:
        print(f"  ceiling: {ceiling} GB (deployment-wide, all users)")
        # Printing the two figures on adjacent lines invites a comparison they
        # do not support, so the difference is said rather than left to be
        # discovered. It is two differences: the sweep counts blocks where this
        # counts content, and the sweep totals every file under a user directory
        # at any depth where this counts only recognised transcript names one
        # level down. So this is a floor on what the ceiling sees.
        print(
            "  (the sweep measures blocks, and counts every file under a user "
            "directory — this counts transcripts only, so it reads low)"
        )
    if stats.files:
        print(f"  oldest {_fmt_mtime(stats.oldest)}, newest {_fmt_mtime(stats.newest)}")
    for user, entry in sorted(
        stats.per_user.items(), key=lambda kv: (-kv[1]["bytes"], kv[0])
    ):
        print(f"  {user:<16} {entry['files']:>5} file(s)  {_fmt_bytes(entry['bytes']):>9}")


def add_user_ensure_arguments(user_ensure_parser):
    """Shared argument definitions for the CLI and role compatibility input."""
    user_ensure_parser.add_argument("--name", required=True, help="User ID (Nextcloud username)")
    provisioning_mode = user_ensure_parser.add_mutually_exclusive_group()
    provisioning_mode.add_argument(
        "--managed",
        action="store_true",
        help=(
            "Record the fields this call writes as set by provisioning. The web "
            "UI then refuses to edit them, and a field left out of a later call "
            "is released."
        ),
    )
    provisioning_mode.add_argument(
        "--seed",
        action="store_true",
        help=(
            "Write a new user in full, but on an existing one only fill an "
            "empty SMS number or an unbound WhatsApp binding. Releases every "
            "field this user had managed, so the web UI owns them."
        ),
    )
    user_ensure_parser.add_argument("--display-name", help="Display name shown in prompts")
    user_ensure_parser.add_argument(
        "--full-name",
        help="Name on mail written as the user; empty to use the display name",
    )
    user_ensure_parser.add_argument("--tz", "--timezone", dest="tz", help="IANA timezone (e.g. America/Los_Angeles)")
    user_ensure_parser.add_argument(
        "--language",
        help="Language of istota's own messages, a BCP 47 tag (e.g. pl, pt-BR); '' for English",
    )
    user_ensure_parser.add_argument(
        "--document-language", action="append", metavar="TAG",
        help=(
            "A language text in the user's pictures and scans is in (repeatable, the most common "
            "first, at most 3; replaces the stored list). English is always read last; '' clears the list"
        ),
    )
    user_ensure_parser.add_argument(
        "--email", action="append", help="User email address (repeatable; replaces existing list when passed)"
    )
    sms_assignment = user_ensure_parser.add_mutually_exclusive_group()
    sms_assignment.add_argument(
        "--sms-number",
        help=(
            "Bind an exact E.164 phone number. The number gains full authority "
            "to create tasks and answer pending confirmations as this user."
        ),
    )
    sms_assignment.add_argument(
        "--clear-sms-number",
        action="store_true",
        help="Remove the user's SMS identity binding.",
    )
    # Not one mutually exclusive group: `--whatsapp-number` and
    # `--whatsapp-bsuid` are the documented explicit-enrollment pair (a
    # username-only user cannot bootstrap by phone), while each of the two
    # destructive flags conflicts with everything else.
    whatsapp_removal = user_ensure_parser.add_mutually_exclusive_group()
    whatsapp_removal.add_argument(
        "--whatsapp-number",
        help=(
            "Bind an exact E.164 WhatsApp number. Used for the first binding "
            "and as an outbound fallback; changing it clears the learned "
            "BSUID unless --whatsapp-bsuid is given in the same command."
        ),
    )
    whatsapp_removal.add_argument(
        "--clear-whatsapp",
        action="store_true",
        help="Remove the user's whole WhatsApp binding.",
    )
    whatsapp_removal.add_argument(
        "--confirm-whatsapp-number",
        action="store_true",
        help=(
            "End the hold on the user's WhatsApp number after it was set up "
            "on another phone. Ask the user first: whoever has the number "
            "now acts as this user on WhatsApp."
        ),
    )
    whatsapp_removal.add_argument(
        "--reset-whatsapp-identity",
        action="store_true",
        help=(
            "Clear only the learned WhatsApp identity (BSUID, send id, "
            "username, service window), keeping the bootstrap number."
        ),
    )
    user_ensure_parser.add_argument(
        "--whatsapp-bsuid",
        help=(
            "Bind a Business-Scoped User ID explicitly. The durable WhatsApp "
            "identity; required for a user who has no phone number on "
            "WhatsApp."
        ),
    )
    user_ensure_parser.add_argument(
        "--trusted-sender", action="append",
        help="Trusted email sender pattern (repeatable; fnmatch syntax)",
    )
    user_ensure_parser.add_argument(
        "--quiet-sender", action="append",
        help="Quiet email sender pattern — mail filed silently, no task "
             "(repeatable; fnmatch syntax)",
    )
    user_ensure_parser.add_argument("--log-channel", help="Talk room token for verbose execution logs")
    user_ensure_parser.add_argument("--alerts-channel", help="Talk room token for confirmations and alerts")
    user_ensure_parser.add_argument("--max-foreground-workers", type=int, help="Per-user fg worker cap (0 = global default)")
    user_ensure_parser.add_argument("--max-background-workers", type=int, help="Per-user bg worker cap (0 = global default)")
    user_ensure_parser.add_argument(
        "--disabled-skill", action="append",
        help="Skill name to exclude from selection (repeatable)",
    )
    user_ensure_parser.add_argument(
        "--disabled-module", action="append",
        help=(
            "Module to opt this user out of (repeatable). One of "
            "feeds, money, location. Pass an empty value to clear."
        ),
    )
    user_ensure_parser.add_argument(
        "--grant", action="append", choices=permissions.PERMISSIONS, metavar="PERMISSION",
        help=(
            "Permission to give this user (repeatable). `develop` lets the bot write "
            "code for them, in a repository tree of their own. Admins always have it."
        ),
    )
    user_ensure_parser.add_argument(
        "--revoke", action="append", choices=permissions.PERMISSIONS, metavar="PERMISSION",
        help="Permission to take away (repeatable). Stops the user's unfinished tasks.",
    )
    correspondent_assignment = user_ensure_parser.add_mutually_exclusive_group()
    correspondent_assignment.add_argument(
        "--correspondent-scope", action="append",
        help=(
            "Skill, or `web` for the native web tools, that mail somebody else "
            "wrote may reach beyond the default (repeatable; replaces the list). "
            "Refuses files, memory, recall and memory_search."
        ),
    )
    correspondent_assignment.add_argument(
        "--clear-correspondent-scopes", action="store_true",
        help="Back to the default set for mail somebody else wrote.",
    )
    user_ensure_parser.add_argument(
        "--answers-to", metavar="HOLDER",
        help=(
            "For an account nobody signs in to: who receives what it reports and may "
            "answer for it, user:<user id> or group:<group id>. '' for a normal account. "
            "Refused for an admin."
        ),
    )
    user_ensure_parser.add_argument(
        "--answers-to-room", metavar="TOKEN",
        help="With a group in --answers-to: the token of that group's own room for notes about mail; '' for none",
    )
    user_ensure_parser.add_argument(
        "--send-from-own-address",
        dest="send_from_own_address", default=None,
        action=argparse.BooleanOptionalAction,
        help=(
            "With --answers-to: send what the bot writes to other people for this account "
            "from the account's own address, in the account's name (default off). Needs "
            "[email] send_as."
        ),
    )
    user_ensure_parser.add_argument(
        "--default-destination",
        help=(
            "Fallback delivery descriptor (e.g. talk, email, both, talk:<token>). "
            "Default 'talk'."
        ),
    )
    user_ensure_parser.add_argument(
        "--default-room",
        metavar="TOKEN",
        help=(
            "Canonical room token a destination naming no room lands in, on "
            "web and on Talk. Empty clears it, and the per-surface default is "
            "worked out again."
        ),
    )
    user_ensure_parser.add_argument(
        "--route", action="append", metavar="PURPOSE=DESCRIPTOR",
        help=(
            "Per-purpose delivery route (repeatable; replaces the routing table "
            "when passed). PURPOSE is one of reply/alert/log/briefing/"
            "notification; DESCRIPTOR is an output_target like email or "
            "matrix:<room>. Empty descriptor clears that purpose."
        ),
    )
    user_ensure_parser.add_argument(
        "--outbound-approval",
        metavar="POLICY",
        help=(
            "Outbound email approval policy for this user: 'off' (send "
            "everything), 'outside_threads' (as 'untrusted', except on a "
            "thread they are part of), 'untrusted' (hold unless every "
            "recipient is trusted), or 'all' (hold unless every recipient is "
            "one of their own "
            "addresses). Pass '' to follow the install default, "
            "[email] outbound_approval_default (the floor when that is unset). "
            "[email] outbound_approval_floor is a minimum: a value weaker than "
            "it has no effect."
        ),
    )
    user_ensure_parser.add_argument(
        "--answer-unknown-senders",
        metavar="on|off",
        help=(
            "Whether the first mail a sender with no trust and no thread sends "
            "to this user's plus address is answered without asking them. Mail "
            "claiming to be from the user or from a flagged sender is still "
            "held; mail over the volume limit or from a quiet sender is filed "
            "without an answer. Pass '' to follow "
            "[email] answer_unknown_senders_default."
        ),
    )
    user_ensure_parser.add_argument(
        "--correspondent-user-md",
        metavar="on|off",
        help=(
            "Whether this user's USER.md and per-skill notes load when Istota "
            "answers someone else's mail. Pass '' for the default: on, unless "
            "unknown senders are answered for this user."
        ),
    )
    user_ensure_parser.add_argument(
        "--mail-model",
        metavar="MODEL[:EFFORT]",
        help=(
            "The model that handles this user's mail: an alias such as `fast` "
            "or a model name. A room's own model still wins. Pass '' for the "
            "deployment's model."
        ),
    )
    user_ensure_parser.add_argument(
        "--external-turn-display",
        # From the shared constant, not a literal: argparse rejects the value
        # before `cmd_user_ensure`'s own check ever runs, so a hardcoded list
        # here is the one that decides, and a fourth copy would make adding a
        # display mode fail with argparse's message while the handler's own
        # error advertised the value as valid.
        choices=list(user_profiles.EXTERNAL_TURN_DISPLAY_VALUES),
        help=(
            "How much of a turn that arrived from outside the room (an email "
            "from an external contact) is shown inline in web chat: 'full', "
            "'collapsed' (default — sender and subject, expandable), or "
            "'hidden'. The turn itself is always shown."
        ),
    )
    user_ensure_parser.add_argument(
        "--default-briefings",
        dest="default_briefings", default=None,
        action=argparse.BooleanOptionalAction,
        help=(
            "Retired migration input; use All users delivery preferences."
        ),
    )
    user_ensure_parser.add_argument(
        "--briefing-email-html",
        dest="briefing_email_html", default=None,
        action=argparse.BooleanOptionalAction,
        help=(
            "Send briefing email as multipart/alternative — HTML with clickable "
            "links plus a plain-text fallback (default on). Pass "
            "--no-briefing-email-html for plain text only."
        ),
    )
    user_ensure_parser.add_argument(
        "--timezone-follow-location",
        dest="timezone_follow_location", default=None,
        action=argparse.BooleanOptionalAction,
        help=(
            "Set this user's timezone from their GPS position once they have "
            "settled in a new zone (default off). Needs the location module; "
            "the user is notified on every change."
        ),
    )


def add_resource_arguments(resource_parser):
    """Shared argument definitions for the CLI and role compatibility input."""
    resource_parser.add_argument("-u", "--user", required=True, help="User ID")
    resource_parser.add_argument("-t", "--type", choices=["folder"], help="Resource type (folder only — other types were retired by the Resources sunset)")
    resource_parser.add_argument("-p", "--path", help="Resource path (required for folder)")
    resource_parser.add_argument("-n", "--name", help="Display name")
    resource_parser.add_argument("--permissions", help="Permissions: read (default) or readwrite")
    resource_parser.add_argument(
        "--extras", action="append",
        help="Extra resource-specific config as key=value (repeatable). "
             "Values parsed as JSON when possible (e.g. default_radius=75 → int).",
    )
    resource_parser.add_argument(
        "--extras-json",
        help="Full extras payload as a JSON object. Overrides --extras pairs.",
    )
    resource_parser.add_argument(
        "--extras-clear", action="store_true",
        help="Wipe extras on the row. Use to explicitly clear what --extras would otherwise preserve.",
    )


def add_briefing_arguments(briefing_parser):
    """Shared argument definitions for the CLI and role compatibility input."""
    briefing_parser.add_argument("-u", "--user", help="User id (required for ensure/delete)")
    briefing_parser.add_argument("--name", help="Briefing name (e.g. 'morning')")
    briefing_parser.add_argument("--cron", help="Cron expression (user TZ), e.g. '0 7 * * 1-5'")
    briefing_parser.add_argument(
        "--conversation-token",
        help="Talk room token (required when output includes 'talk')",
    )
    briefing_parser.add_argument(
        "--output",
        help="Delivery target: web / talk / email / ntfy, or a comma list / "
             "surface:channel descriptor. Left out: what the briefing already "
             "has; for a new one, talk with --conversation-token, else web",
    )
    briefing_parser.add_argument(
        "--disabled",
        action="store_true",
        help="Mark this briefing as disabled (drops the corresponding TOML entry without scheduling)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Istota CLI")
    parser.add_argument("-c", "--config", help="Path to config file")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose (DEBUG) logging")
    parser.add_argument(
        "--version", action="version", version=f"istota {_installed_version()}",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    push_parser = subparsers.add_parser("push", help="iOS push diagnostics")
    push_commands = push_parser.add_subparsers(dest="push_action", required=True)
    push_test = push_commands.add_parser("test", help="Send a test alert to a user's registered devices")
    push_test.add_argument("--user", required=True)
    push_test.add_argument("--message", default="Push notifications are connected.")
    push_keygen = push_commands.add_parser(
        "keygen", help="Write the private push signing key to [push] signing_key_path",
    )
    push_keygen.add_argument(
        "--force", action="store_true",
        help="Replace an existing key; every enrolled device must re-enroll",
    )
    push_import_key = push_commands.add_parser(
        "import-key", help="Write the private push signing key read from stdin to [push] signing_key_path",
    )
    push_import_key.add_argument(
        "--force", action="store_true",
        help="Replace an existing key; every enrolled device must re-enroll",
    )

    # apply
    apply_parser = subparsers.add_parser(
        "apply",
        help="Reconcile config.toml with a declarative plan (exit 0 unchanged, 2 changed, 1 refused)",
    )
    apply_parser.add_argument(
        "-f", "--file", required=True,
        help=(
            "The plan: TOML, or JSON when the name ends in .json; - reads it from stdin "
            "(JSON when it opens with {). Its [config] table is the whole config.toml"
        ),
    )
    apply_parser.add_argument(
        "--dry-run", action="store_true",
        help="Print the diff and the exit code it would take; write nothing",
    )
    apply_parser.add_argument(
        "--check", action="store_true",
        help="Validate the plan only: read no config, write nothing (exit 0 valid, 1 refused)",
    )
    apply_parser.add_argument(
        "--json", action="store_true",
        help="With --check: print {\"problems\": [...], \"error\": ...} on stdout",
    )
    apply_parser.add_argument("--format", choices=("text", "json"), help="Execution report format (default: text)")
    apply_parser.add_argument("--user", action="append", help="Apply only this declared user; repeat for several users")
    apply_parser.add_argument("--actor", help="Enabled current owner acting on group briefings (required for group writes)")
    apply_parser.add_argument("--continue-on-error", action="store_true", help="Continue later users after a runtime failure")
    apply_parser.add_argument("--prune", action="store_true", help="Prune undeclared entries in supplied collections")
    apply_parser.add_argument("--patch", action="append", metavar="SOURCE=DEST", help="Rewrite selected path prefixes; repeat for several patches")
    apply_parser.add_argument("--input-format", choices=("plan", "role-vars"), default="plan", help="Plan or private role variable envelope")
    apply_parser.add_argument("--secrets-file", help="Private TOML/JSON credential sidecar")
    apply_parser.add_argument("--prune-secrets", action="store_true", help="Prune eligible named secret slots; requires --prune")

    def _backup_count(value: str) -> int:
        count = int(value)
        if count < 1:
            raise argparse.ArgumentTypeError("keep at least one backup")
        return count

    apply_parser.add_argument(
        "--backup", type=_backup_count, metavar="N",
        help="Before replacing config.toml, keep it as config.toml.bak.<UTC time>, and the newest N of those",
    )

    snapshot_parser = subparsers.add_parser("snapshot", help="Export application settings without credential values")
    snapshot_parser.add_argument("-o", "--output", help="Private output file (default: stdout)")
    snapshot_parser.add_argument(
        "--format", choices=("toml", "json", "ansible"), default="toml",
        help="ansible: JSON under an istota_plan key, a group_vars file for the management role")
    snapshot_parser.add_argument("--user", action="append", help="Export only this user; repeat for several users")
    snapshot_parser.add_argument("--no-meta", action="store_true", help="Omit snapshot metadata")
    snapshot_parser.add_argument("--patch", action="append", metavar="SOURCE=DEST", help="Rewrite selected path prefixes")

    # config-request: the host applier's half of the web config editor
    config_request_parser = subparsers.add_parser(
        "config-request",
        help="Take, mark and finish a web config change request (run by istota-stack config-apply)",
    )
    config_request_subparsers = config_request_parser.add_subparsers(
        dest="config_request_action", required=True,
    )
    config_request_take = config_request_subparsers.add_parser(
        "take",
        help="Claim the oldest pending request and write plan.json, files.json and claude-code; print its id",
    )
    config_request_take.add_argument("--out", required=True, help="Directory to write the three files into")
    config_request_finish = config_request_subparsers.add_parser(
        "finish", help="Record the host's outcome for a taken request",
    )
    config_request_finish.add_argument("--id", type=int, required=True, help="Request id")
    config_request_finish.add_argument(
        "--status", required=True, choices=["applied", "unchanged", "refused", "failed"],
    )
    config_request_finish.add_argument(
        "--output-file", required=True,
        help="The host's output; lines holding a credential value from the files beside it are removed",
    )
    config_request_mark = config_request_subparsers.add_parser(
        "mark", help="Mark a taken request as building an image",
    )
    config_request_mark.add_argument("--id", type=int, required=True, help="Request id")
    config_request_mark.add_argument("--status", required=True, choices=["building"])

    # migrate
    migrate_parser = subparsers.add_parser("migrate", help="One-time migrations between deployment shapes")
    migrate_subparsers = migrate_parser.add_subparsers(dest="migrate_action", required=True)
    migrate_subparsers.add_parser(
        "import-bare-metal",
        help="Import a bare-metal install's export (exit 0 done, 1 refused, 2 partial); see --help",
    )
    migrate_subparsers.add_parser(
        "workspace-paths",
        help="Rewrite a migrated install's old host paths in users' bot directories; see --help",
    )
    migrate_subparsers.add_parser(
        "restore-workspace",
        help="Restore the key (stdin), config and databases from the workspace's backups onto a new stack; see --help",
    )
    migrate_subparsers.add_parser(
        "role-vars",
        help="Write the management role's variables from the old bare-metal role's vault; see --help",
    )

    # init
    init_parser = subparsers.add_parser("init", help="Initialize database")
    init_parser.add_argument(
        "--relocate-rooms", action="store_true",
        help="Migrate room identities and reconcile workspace files; stop all writers first",
    )
    init_parser.add_argument(
        "--check-schema", action="store_true",
        help=f"Only ask whether this release can run the database: exit 0, or "
             f"{EXIT_SCHEMA_TOO_NEW} when a newer release migrated it. Writes nothing",
    )
    init_parser.add_argument(
        "--scheduler-stopped", action="store_true",
        help="With --relocate-rooms: no task is executing (scheduler stopped, no "
             "`istota task -x` or `istota run`), so recover the task rows left in flight, "
             "as the scheduler's next start would",
    )

    # cli-auth
    cli_auth_parser = subparsers.add_parser(
        "cli-auth", help="The claude CLI's authentication ([brain.claude_code] auth)",
    )
    cli_auth_subparsers = cli_auth_parser.add_subparsers(dest="cli_auth_action", required=True)
    cli_auth_subparsers.add_parser(
        "sync-credentials-file",
        help="Write ~/.claude/.credentials.json under \"subscription\" with a token, "
             "remove it otherwise",
    )

    # local-models
    local_models_parser = subparsers.add_parser(
        "local-models", help="Speech and memory-search models this install runs itself",
    )
    local_models_commands = local_models_parser.add_subparsers(dest="local_models_action", required=True)
    lm_list = local_models_commands.add_parser("list", help="Each model, whether it is installed, its size and memory")
    lm_list.add_argument("--json", action="store_true", help="Print JSON")
    lm_download = local_models_commands.add_parser("download", help="Download a model and check its checksum")
    lm_download.add_argument("name", metavar="NAME", help="A name from `list`")
    lm_remove = local_models_commands.add_parser("remove", help="Delete a model's files")
    lm_remove.add_argument("name", metavar="NAME", help="A name from `list`")
    lm_remove.add_argument("--force", action="store_true", help="Also when the model is in use")
    lm_prune = local_models_commands.add_parser("prune", help="List model files nothing uses, with their size")
    lm_prune.add_argument("--yes", action="store_true", help="Delete them")
    lm_prune.add_argument("--json", action="store_true", help="Print JSON")

    # doctor
    doctor_parser = subparsers.add_parser(
        "doctor", help="Check the runtime this deployment actually has"
    )
    doctor_parser.add_argument("--json", action="store_true", help="Machine-readable output")
    doctor_parser.add_argument(
        "--deep",
        action="store_true",
        help="Include checks that spawn a sandbox namespace (slower)",
    )
    doctor_parser.add_argument(
        "--live",
        action="store_true",
        help="Include checks that call the configured model (billed)",
    )
    doctor_parser.add_argument(
        "--only",
        action="append",
        metavar="PREFIX",
        help="Run only checks whose name starts with PREFIX (repeatable)",
    )
    doctor_parser.add_argument(
        "--scope",
        choices=["image", "deployment"],
        help=(
            "Narrow to facts about the image (answerable by a bare `docker run`) "
            "or about the deployment (needs a mount, a database, a network)"
        ),
    )

    # task
    task_parser = subparsers.add_parser("task", help="Submit a task")
    task_parser.add_argument("prompt", nargs="?", help="Task prompt (or read from stdin)")
    task_parser.add_argument("-u", "--user", required=True, help="A configured user's id")
    task_parser.add_argument("-x", "--execute", action="store_true", help="Execute immediately")
    task_parser.add_argument("--dry-run", action="store_true", help="Show prompt without executing")
    task_parser.add_argument("-t", "--conversation-token", help="Conversation token (room ID) for context lookup")
    task_parser.add_argument("--source-type", help="Source type (cli, talk, briefing, email, istota_file)")
    task_parser.add_argument("--no-context", action="store_true", help="Disable conversation context lookup")

    # run
    run_parser = subparsers.add_parser("run", help="Process pending tasks")
    run_parser.add_argument("--once", action="store_true", help="Process only one task")
    run_parser.add_argument("--briefings", action="store_true", help="Check and queue briefings first")
    run_parser.add_argument("--dry-run", action="store_true", help="Print what each pending task would run, and change nothing")

    # setup (first-run setup of the stack, inside the image)
    setup_parser = subparsers.add_parser(
        "setup", help="First-run setup of the stack (inside the istota image)",
    )
    setup_parser.add_argument(
        "--workspace",
        help="With --nextcloud-url: mount (the rclone mount, the default) or local",
    )
    setup_parser.add_argument(
        "--brain", choices=["claude_code", "native"], help="Model backend (skip detection)",
    )
    setup_parser.add_argument(
        "--native-provider",
        help="Native brain provider: anthropic, openrouter, or an id of your own "
             "(with --native-provider-kind and --native-base-url); no default",
    )
    setup_parser.add_argument(
        "--native-provider-kind",
        help="An own provider's kind: openai_compat (the default), anthropic or openrouter",
    )
    setup_parser.add_argument("--native-base-url", help="An own provider's API base URL")
    setup_parser.add_argument(
        "--native-model",
        help="Native brain main model id (default: a suggested one for anthropic and "
             "openrouter; an own provider needs it)",
    )
    for tier in ("fast", "general", "smart"):
        setup_parser.add_argument(
            f"--native-model-{tier}", metavar="MODEL",
            help=f"A model of its own for the {tier} tier (default: the main model)",
        )
    setup_parser.add_argument(
        "--anthropic-model-listing-key-file", metavar="PATH",
        help="A file holding the key used only to list Anthropic's models (optional; "
             "never read from the environment)",
    )
    setup_parser.add_argument("--user", help="The first admin's user id")
    setup_parser.add_argument("--display-name", help="Display name")
    setup_parser.add_argument("--timezone", help="Timezone (default: unset, read as UTC)")
    setup_parser.add_argument("--email", action="store_true", help="Enable email surface")
    setup_parser.add_argument("--location", action="store_true", help="Enable GPS/location tracking")
    setup_parser.add_argument(
        "--no-money", action="store_true",
        help="Disable the money module (double-entry accounting; on by default)",
    )
    setup_parser.add_argument(
        "--no-health", action="store_true",
        help="Disable the health module (body stats, lab results; on by default)",
    )
    setup_parser.add_argument(
        "--no-feeds", action="store_true",
        help="Disable the feeds module (RSS/Atom reader; on by default)",
    )
    setup_parser.add_argument(
        "--no-briefings", action="store_true",
        help="Disable the briefings module (scheduled digests; on by default)",
    )
    setup_parser.add_argument("--yes", action="store_true", help="Non-interactive; take defaults + flags")
    setup_parser.add_argument("--force", action="store_true", help="Overwrite an existing config")
    # Credentials for a --yes run come from the environment, under the names
    # the daemon reads.
    setup_parser.add_argument(
        "--shape", choices=["container"],
        help="The install to set up; the image sets ISTOTA_SETUP_SHAPE=container",
    )
    setup_parser.add_argument(
        "--vm-dir", help="Also write the stack's .env, host.env and secrets/ here (container)",
    )
    setup_parser.add_argument("--data-dir", help="The state volume (container; default /data)")
    setup_parser.add_argument("--bot-name", help="User-facing bot name (container)")
    setup_parser.add_argument("--user-email", help="The first admin's email address (container)")
    setup_parser.add_argument("--hostname", help="Public hostname browsers use (container)")
    setup_parser.add_argument(
        "--ingress", choices=["direct", "proxied", "local"], help="How the stack is reached (container)",
    )
    setup_parser.add_argument("--upstream-proxy", help="Proxied ingress: the upstream's address(es)")
    setup_parser.add_argument("--listen-addr", help="Proxied ingress: the private address to listen on")
    setup_parser.add_argument("--listen-port", type=int, help="Proxied ingress: the port to listen on")
    setup_parser.add_argument(
        "--tls-cert-source", choices=["acme", "files", "self-signed", "none"],
        help="Certificate source: acme or files for direct ingress; self-signed, files or none for proxied",
    )
    setup_parser.add_argument(
        "--storage", choices=["local", "host-folder"],
        help="Workspace: the state volume, or a folder the host shares in at /mnt/shared "
        "(the local VM; kept on a re-run). A Nextcloud is --nextcloud-url (container)",
    )
    setup_parser.add_argument("--nextcloud-url", help="Existing Nextcloud, as the stack reaches it")
    setup_parser.add_argument("--nextcloud-public-url", help="The same Nextcloud, as browsers reach it")
    setup_parser.add_argument("--nextcloud-user", help="The bot's Nextcloud user")
    setup_parser.add_argument(
        "--nextcloud-dav-prefix", help="Folder in the bot's files holding the workspace",
    )
    setup_parser.add_argument(
        "--no-nextcloud-auto-share", action="store_true",
        help="Do not share each user's bot folder back to them over OCS",
    )
    setup_parser.add_argument("--no-talk", action="store_true", help="Leave Nextcloud Talk off")
    setup_parser.add_argument("--oauth-client-id", help="Nextcloud OAuth2 client id for web login")
    setup_parser.add_argument(
        "--no-email-login", action="store_true", help="Leave email sign-in off for the web UI",
    )
    from .mail.providers import CLI_IDS  # noqa: PLC0415 - keep the import graph lean

    setup_parser.add_argument(
        "--email-provider", choices=CLI_IDS,
        help="Who hosts the bot's mailbox (with --email); fills in the servers and ports known for it",
    )
    setup_parser.add_argument("--imap-host", help="IMAP host (with --email)")
    setup_parser.add_argument("--imap-port", type=int, help="IMAP port (with --email; default 993)")
    setup_parser.add_argument("--imap-user", help="IMAP user (with --email)")
    setup_parser.add_argument("--smtp-host", help="SMTP host (with --email)")
    setup_parser.add_argument("--smtp-port", type=int, help="SMTP port (with --email; default 587)")
    setup_parser.add_argument("--bot-email", help="The bot's email address (with --email)")
    setup_parser.add_argument(
        "--authserv-id",
        help="Your receiving mail server's authserv-id, the first field of the "
             "Authentication-Results header it adds (with --email); turns on the sender check",
    )
    setup_parser.add_argument("--caldav-url", help="CalDAV server, without Nextcloud (container)")
    setup_parser.add_argument("--caldav-username", help="CalDAV username (with --caldav-url)")
    setup_parser.add_argument("--developer", action="store_true", help="Enable the developer skill")
    setup_parser.add_argument(
        "--profile", action="append",
        help="Compose profile to enable: browser, signaling, location, whatsapp-baileys (repeatable)",
    )
    # Its two keys, like every credential, are never options.
    setup_parser.add_argument(
        "--vpn-provider",
        help="Read websites through a VPN: the WireGuard provider, or custom for "
             "any other server; turns the VPN on",
    )
    setup_parser.add_argument(
        "--vpn-address", help="The IPv4 address on the Address line of the provider's WireGuard file",
    )
    setup_parser.add_argument(
        "--vpn-use", action="append",
        help="What reads through the VPN: browser, web_fetch or feeds; all or none (repeatable)",
    )
    setup_parser.add_argument(
        "--vpn-host", action="append",
        help="A website to read through the VPN, with its subdomains; all for every website (repeatable)",
    )
    setup_parser.add_argument(
        "--vpn-direct-host", action="append",
        help="A website to read without the VPN, with its subdomains (repeatable)",
    )
    setup_parser.add_argument(
        "--vpn-when-down",
        help="What reads of those websites do if the VPN stays down: direct (the default, fail open) "
             "or block (fail closed)",
    )
    setup_parser.add_argument(
        "--vpn-country", action="append",
        help="A country the VPN may leave from, by its English name; any for no limit (repeatable)",
    )
    setup_parser.add_argument(
        "--vpn-city", action="append", help="A city the VPN may leave from (repeatable)",
    )
    setup_parser.add_argument(
        "--vpn-relay", action="append",
        help="An exact server of the provider, instead of a country and city (repeatable)",
    )
    setup_parser.add_argument("--vpn-endpoint", help="With custom: the server, as IPv4:port")
    setup_parser.add_argument("--vpn-public-key", help="With custom: the server's public key")
    setup_parser.add_argument(
        "--no-vpn", action="store_true", help="Turn the VPN off; its settings and keys are kept",
    )
    setup_parser.add_argument(
        "--speech-model", metavar="MODEL",
        help="What turns recordings into text: cohere-2b, cohere-nano, a GGUF file on Hugging Face as "
        "<owner>/<repository>/<file>.gguf, or off (container)",
    )
    setup_parser.add_argument(
        "--web", action="store_true",
        help="Run setup in a browser instead; with --force, change an existing setup (container; needs --vm-dir)",
    )
    setup_parser.add_argument(
        "--local", action="store_true",
        help="With --web: plain HTTP on port 8080, for a page opened on this machine",
    )
    setup_parser.add_argument(
        "--snapshot", metavar="DIR",
        help="Copy config.toml, managed.json and secrets/ into DIR before a web re-run (container)",
    )
    setup_parser.add_argument(
        "--restore", metavar="DIR",
        help="Put back what --snapshot took, then remove DIR (container)",
    )
    setup_parser.add_argument(
        "--desktop-app", action="store_true",
        help="Make an existing local install the Mac app's: login codes, host.env's "
        "ISTOTA_DESKTOP_APP and the local cookie setting (container; needs --vm-dir)",
    )
    # The Mac's VM_PROBE looks for this option's name in the deployed cli.py.
    setup_parser.add_argument(
        "--forwarded-port", type=int, metavar="N",
        help="Move an existing local install to localhost:N, every other setting kept "
        "(the Mac's `istota-stack set-port`; container; needs --vm-dir)",
    )
    setup_parser.add_argument(
        "--public-address", metavar="NAME",
        help="Serve an existing local install at https://NAME too, every other setting kept "
        "(`istota-stack public-address`; container; needs --vm-dir and --public-front)",
    )
    setup_parser.add_argument(
        "--public-front", choices=("cloudflare", "proxy"),
        help="With --public-address: what is in front, the stack's own Cloudflare tunnel or a proxy you run",
    )
    setup_parser.add_argument(
        "--no-public-address", action="store_true",
        help="Take the public address of a local install away (container; needs --vm-dir)",
    )

    # serve (combined local launcher: scheduler + web in one process)
    serve_parser = subparsers.add_parser(
        "serve", help="Run the scheduler loop and web server in one process (development on a checkout)",
    )
    serve_parser.add_argument("--host", help="Web bind host (default 127.0.0.1)")
    serve_parser.add_argument("--port", type=int, help="Web port (default from [web] port)")
    serve_parser.add_argument(
        "--env-file", help="Path to a KEY=VALUE secrets env file to source before start",
    )

    # repl
    repl_parser = subparsers.add_parser(
        "repl", help="Interactive terminal assistant (full-stack, streamed)",
    )
    repl_parser.add_argument("-u", "--user", help="User id (defaults to the sole/admin user)")
    repl_parser.add_argument(
        "-t", "--token", help="Resume a named conversation token (default: a fresh one)",
    )
    repl_parser.add_argument(
        "--workspace", default="cwd",
        help="Working directory: cwd (default) | standard (per-user temp) | PATH",
    )
    repl_parser.add_argument("--model", help="Model alias for turns (e.g. opus, sonnet)")
    repl_parser.add_argument("--effort", help="Reasoning effort (low|medium|high|xhigh|max)")

    # list
    list_parser = subparsers.add_parser("list", help="List tasks")
    list_parser.add_argument("-s", "--status", help="Filter by status")
    list_parser.add_argument("-u", "--user", help="Filter by user")
    list_parser.add_argument("-n", "--limit", type=int, default=20, help="Max results")

    # usage — token/cost reporting. Operator-facing only: it runs from the
    # operator's shell, so per-user cost data never reaches a user-facing
    # surface and `--user` is a convenience filter rather than a boundary.
    usage_parser = subparsers.add_parser(
        "usage", help="Report token and cost usage"
    )
    usage_parser.add_argument(
        "--days", type=int, default=30, help="Window size in days (default: 30)"
    )
    usage_parser.add_argument("--since", help="Start date, YYYY-MM-DD")
    usage_parser.add_argument(
        "--until",
        help="End date, YYYY-MM-DD (inclusive — expanded to the following midnight)",
    )
    usage_parser.add_argument("-u", "--user", help="Filter by user")
    usage_parser.add_argument("--brain", help="Filter by brain kind")
    usage_parser.add_argument("--source", help="Filter by task source type")
    usage_parser.add_argument("--model", help="Filter by model")
    usage_parser.add_argument(
        "--origin", help="Filter by origin (task, sleep_cycle, health_ocr, …)"
    )
    usage_parser.add_argument(
        "--by",
        choices=["day", "user", "model", "source", "brain", "origin"],
        help="Group results",
    )
    usage_parser.add_argument(
        "--json", action="store_true", help="Emit JSON instead of a table"
    )

    # show
    show_parser = subparsers.add_parser("show", help="Show task details")
    show_parser.add_argument("task_id", type=int, help="Task ID")

    # resource — folder-only operator command (Resources sunset). The
    # other declarable types were retired; folder survives as the mechanism
    # for mounting an out-of-workspace path into the sandbox.
    resource_parser = subparsers.add_parser("resource", help="Manage user folder mounts")
    resource_parser.add_argument("action", choices=["list", "add", "ensure"], help="Action")
    add_resource_arguments(resource_parser)

    # briefing
    briefing_parser = subparsers.add_parser("briefing", help="Manage briefings")
    briefing_parser.add_argument(
        "action", choices=["list", "ensure", "delete"], help="Action",
    )
    add_briefing_arguments(briefing_parser)

    # secret (encrypted per-user credentials)
    secret_parser = subparsers.add_parser(
        "secret",
        help="Manage per-user encrypted secrets (Ansible-friendly, idempotent)",
    )
    secret_parser.add_argument(
        "action",
        choices=["ensure", "list", "remove", "export", "import", "vault-new", "retire"],
        help="Action",
    )
    secret_parser.add_argument("-u", "--user", help="User id")
    secret_parser.add_argument("path", nargs="?", help="KeePass file to import")
    secret_parser.add_argument("--out", help="New KeePass export path")
    secret_parser.add_argument("--keyfile", help="Source key file for import")
    secret_parser.add_argument("--include-changed", action="store_true", help="Import changed entries too")
    secret_parser.add_argument("--slug", help="Generated credential title (vault-new only)")
    secret_parser.add_argument("--username", help="Username (vault-new only)")
    secret_parser.add_argument("--url", help="Site URL (vault-new only)")
    secret_parser.add_argument("--length", type=int, default=24, help="Generated password length")
    secret_parser.add_argument("--no-symbols", action="store_true", help="Omit symbols from the generated password")
    secret_parser.add_argument("--name", help="Generated credential name (retire only)")
    secret_parser.add_argument("--yes", action="store_true", help="Confirm a retire")
    secret_parser.add_argument(
        "--service",
        help="Service name (karakeep, monarch, overland, feeds, ...)",
    )
    secret_parser.add_argument("--key", help="Secret key within the service")
    secret_parser.add_argument(
        "--value",
        help="Secret value (ensure only). Use `secret remove` to clear.",
    )
    secret_parser.add_argument(
        "--value-stdin", action="store_true",
        help="Read the value from stdin instead, keeping it off the command line (ensure only)",
    )

    # mail-account: mail accounts a user connected. Passwords from stdin only.
    mail_account_parser = subparsers.add_parser(
        "mail-account", allow_abbrev=False,
        help="Manage a user's connected mail accounts (idempotent; passwords on stdin)",
    )
    mail_account_subparsers = mail_account_parser.add_subparsers(
        dest="mail_account_action", required=True,
    )
    ma_list = mail_account_subparsers.add_parser("list", help="List a user's accounts", allow_abbrev=False)
    ma_list.add_argument("user")
    ma_list.add_argument("--json", action="store_true", help="Emit JSON")
    ma_ensure = mail_account_subparsers.add_parser(
        "ensure", allow_abbrev=False,
        help="Create or update an account by slug; options left off keep their value",
    )
    ma_ensure.add_argument("user")
    ma_ensure.add_argument("slug")
    ma_ensure.add_argument("--rename-to", help="New slug for an existing account (keeps its passwords)")
    ma_ensure.add_argument("--label")
    ma_ensure.add_argument("--permission", choices=["read", "read_send"])
    ma_ensure.add_argument("--imap-host")
    ma_ensure.add_argument("--imap-port", type=int)
    ma_ensure.add_argument("--imap-security", choices=["tls", "starttls"])
    ma_ensure.add_argument("--imap-username")
    ma_ensure.add_argument("--default-folder")
    ma_ensure_smtp = ma_ensure.add_mutually_exclusive_group()
    ma_ensure_smtp.add_argument("--smtp-host")
    ma_ensure_smtp.add_argument(
        "--no-smtp", action="store_true", help="Remove SMTP; the account becomes read-only",
    )
    ma_ensure.add_argument("--smtp-port", type=int)
    ma_ensure.add_argument("--smtp-security", choices=["tls", "starttls"])
    ma_ensure.add_argument(
        "--smtp-same-login", action=argparse.BooleanOptionalAction, default=None,
        help="SMTP signs in with the IMAP username and password",
    )
    ma_ensure.add_argument("--smtp-username")
    ma_ensure.add_argument("--from-address")
    ma_ensure.add_argument("--from-name")
    ma_ensure.add_argument("--sent-folder", help="Folder a sent copy goes to; empty for none")
    ma_ensure.add_argument("--enabled", action=argparse.BooleanOptionalAction, default=None)
    for verb, help_text in (
        ("set-password", "Store a password read from stdin"),
        ("clear-password", "Delete a stored password"),
    ):
        ma_password = mail_account_subparsers.add_parser(verb, help=help_text, allow_abbrev=False)
        ma_password.add_argument("user")
        ma_password.add_argument("slug")
        ma_which = ma_password.add_mutually_exclusive_group(required=True)
        ma_which.add_argument("--imap", action="store_true")
        ma_which.add_argument("--smtp", action="store_true")
    ma_remove = mail_account_subparsers.add_parser(
        "remove", allow_abbrev=False,
        help="Remove an account, its passwords and its pending drafts",
    )
    ma_remove.add_argument("user")
    ma_remove.add_argument("slug")
    ma_test = mail_account_subparsers.add_parser(
        "test", allow_abbrev=False,
        help="Sign in to an account's IMAP (and SMTP when it may send); sends nothing",
    )
    ma_test.add_argument("user")
    ma_test.add_argument("slug")

    # alias
    alias_parser = subparsers.add_parser(
        "alias", allow_abbrev=False,
        help="Alias addresses at the bot's domain (needs [email] catchall_domain)",
    )
    alias_subparsers = alias_parser.add_subparsers(dest="alias_action", required=True)
    alias_new = alias_subparsers.add_parser("new", help="Make an alias and print it", allow_abbrev=False)
    alias_new.add_argument("--service", required=True, help="What it is for: a-z, 0-9, _ and -")
    alias_new.add_argument("--user", help="Whose it is; default the only user there is")
    alias_new.add_argument(
        "--purpose", choices=["notify", "discard"], default="notify",
        help="notify keeps the mail and tells the user; discard only counts it",
    )
    alias_new.add_argument("--label", help="The name the user sees")
    alias_list = alias_subparsers.add_parser("list", help="List aliases", allow_abbrev=False)
    alias_whose = alias_list.add_mutually_exclusive_group()
    alias_whose.add_argument("--user", help="Whose; default the only user there is")
    alias_whose.add_argument("--all", action="store_true", help="Everybody's")
    for verb, help_text in (
        ("show", "One alias and every domain that wrote to it"),
        ("revoke", "Turn an alias off; mail to it is dropped"),
        ("restore", "Turn a revoked alias on again"),
        ("inbox", "The mail sent to an alias, newest first"),
    ):
        alias_verb = alias_subparsers.add_parser(verb, help=help_text, allow_abbrev=False)
        alias_verb.add_argument("alias", help="The alias address")
        if verb == "inbox":
            alias_verb.add_argument("-n", "--limit", type=int, default=10, help="Max messages to print")
    alias_reply = alias_subparsers.add_parser(
        "reply", help="Answer a mail sent to an alias, from that alias", allow_abbrev=False)
    alias_reply.add_argument("message", type=int, help="The number `istota alias inbox` prints before it")
    alias_text = alias_reply.add_mutually_exclusive_group(required=True)
    alias_text.add_argument("--body", help="The reply")
    alias_text.add_argument("--body-file", help="Read the reply from a file")

    # email
    email_parser = subparsers.add_parser("email", help="Email management")
    email_parser.add_argument("action", choices=["poll", "list", "test", "probe"], help="Action")
    email_parser.add_argument("-n", "--limit", type=int, default=20, help="Max emails to list")
    email_parser.add_argument("--to", help="Recipient for test email")
    email_parser.add_argument("--subject", help="Subject for test email")
    email_parser.add_argument("--body", help="Body for test email")
    email_parser.add_argument("--json", action="store_true", help="Print the probe's result as JSON")

    # user (with subparsers)
    # Disable option abbreviation: --password must never mean --password-stdin.
    egress_parser = subparsers.add_parser(
        "egress", help="What a user's scheduled work may reach", allow_abbrev=False,
    )
    egress_subparsers = egress_parser.add_subparsers(dest="egress_action", required=True)
    egress_list = egress_subparsers.add_parser("list", help="A user's subjects", allow_abbrev=False)
    egress_list.add_argument("user")
    egress_list.add_argument("--json", action="store_true")
    egress_grant = egress_subparsers.add_parser(
        "grant", help="Approve a host, skill:<name>, open, public or mail", allow_abbrev=False,
    )
    egress_grant.add_argument("user")
    egress_grant.add_argument("subject", help="cron:<job> or assignment:<id>")
    egress_grant.add_argument("entry")
    egress_grant.add_argument(
        "--digest",
        help="Required for open, public or mail: the digest `egress list` prints with the job's text",
    )
    egress_revoke = egress_subparsers.add_parser("revoke", help="Remove an entry", allow_abbrev=False)
    egress_revoke.add_argument("user")
    egress_revoke.add_argument("subject")
    egress_revoke.add_argument("entry", help="A stored entry, as `istota egress list --json` shows it")
    traffic_parser = subparsers.add_parser(
        "traffic", help="The record of where tasks sent something", allow_abbrev=False,
    )
    traffic_subparsers = traffic_parser.add_subparsers(dest="traffic_action", required=True)
    try_limits = traffic_subparsers.add_parser(
        "try-limits", allow_abbrev=False,
        help="What other limits would have found in the stored rows. Changes nothing",
    )
    try_limits.add_argument(
        "--limit", metavar="PATH=BYTES", type=_path_and_bytes, action="append", default=[],
        help="A send to a site nobody asked for is found from this size on. Repeatable",
    )
    try_limits.add_argument(
        "--allowance", metavar="PATH=BYTES", type=_path_and_bytes, action="append", default=[],
        help="What does not count for each contact, such as a handshake. Repeatable",
    )
    try_limits.add_argument("--refusals", type=int, metavar="N", help="Refusals within six minutes")
    try_limits.add_argument("--hosts", type=int, metavar="N", help="The different hosts among them")
    try_limits.add_argument("--json", action="store_true", help="Everything, as JSON")
    auth_parser = subparsers.add_parser("auth", help="Web login identities", allow_abbrev=False)
    auth_subparsers = auth_parser.add_subparsers(dest="auth_action", required=True)
    auth_subparsers.add_parser("list", help="List web identities and profile status", allow_abbrev=False)
    auth_add = auth_subparsers.add_parser("add", help="Attach an email login", allow_abbrev=False)
    auth_add.add_argument("user_id")
    auth_add.add_argument("--email", required=True)
    auth_add.add_argument("--create-user", action="store_true")
    auth_add_mode = auth_add.add_mutually_exclusive_group()
    auth_add_mode.add_argument("--send-invite", action="store_true")
    auth_add_mode.add_argument("--print-link", action="store_true")
    auth_add_mode.add_argument("--password-stdin", action="store_true")
    auth_password = auth_subparsers.add_parser("set-password", help="Set a password directly", allow_abbrev=False)
    auth_password.add_argument("user_id")
    auth_password.add_argument("--password-stdin", action="store_true")
    for verb in ("invite", "reset"):
        auth_link = auth_subparsers.add_parser(verb, help="Send a fresh link (or print it)", allow_abbrev=False)
        auth_link.add_argument("user_id")
        auth_link_mode = auth_link.add_mutually_exclusive_group()
        auth_link_mode.add_argument("--send", action="store_true", help="Send by email (default)")
        auth_link_mode.add_argument("--print-link", action="store_true")
    auth_code = auth_subparsers.add_parser(
        "sign-in-code", allow_abbrev=False,
        help="Print a fresh code for the user's pending email sign-in (it works only in their browser)",
    )
    auth_code.add_argument("user_id")
    auth_step_up = auth_subparsers.add_parser(
        "step-up-code", allow_abbrev=False,
        help="Print a fresh code for the admin action the user is confirming (it works only in their session)",
    )
    auth_step_up.add_argument("user_id")
    for verb in ("disable", "enable", "logout-all", "remove"):
        auth_mutation = auth_subparsers.add_parser(verb, allow_abbrev=False)
        auth_mutation.add_argument("user_id")
        if verb in ("disable", "remove"):
            auth_mutation.add_argument(
                "--force", action="store_true", help="Also for the last admin who can sign in",
            )

    web_parser = subparsers.add_parser("web", help="The web UI", allow_abbrev=False)
    web_subparsers = web_parser.add_subparsers(dest="web_action", required=True)
    web_login_code = web_subparsers.add_parser(
        "login-code", allow_abbrev=False,
        help="Print a one-use login code for the Mac app (local_code installs)",
    )
    web_login_code.add_argument("--user", help="The user to sign in; needed when more than one has a profile")

    user_parser = subparsers.add_parser("user", help="User management")
    user_subparsers = user_parser.add_subparsers(dest="user_action", required=True)

    # user list
    user_subparsers.add_parser("list", help="List configured users")

    # user lookup
    user_lookup_parser = user_subparsers.add_parser("lookup", help="Look up user by email")
    user_lookup_parser.add_argument("--email", required=True, help="Email address to lookup")

    # user init
    user_init_parser = user_subparsers.add_parser("init", help="Initialize bot-managed directories")
    user_init_parser.add_argument("username", help="User ID to initialize")
    user_init_parser.add_argument("--init-memory", action="store_true", help="Create initial memory file")

    # user status
    user_status_parser = user_subparsers.add_parser("status", help="Show user directory status")
    user_status_parser.add_argument("username", help="User ID to check")

    # user ensure  (Phase 6: idempotent profile upsert; replaces per-user TOML in Ansible)
    user_ensure_parser = user_subparsers.add_parser(
        "ensure",
        help="Create or update a user profile row (idempotent; for Ansible)",
    )
    add_user_ensure_arguments(user_ensure_parser)

    # user show  (Phase 6: dump the DB row as JSON)
    user_show_parser = user_subparsers.add_parser("show", help="Show stored profile row as JSON")
    user_show_parser.add_argument("--name", required=True, help="User ID")

    user_remove_parser = user_subparsers.add_parser(
        "remove", help="Remove a user's profile row, credentials and the rows keyed on them"
    )
    user_remove_parser.add_argument("--name", required=True, help="User ID")

    # Group administration shares the web application policy and transactions.
    group_parser = subparsers.add_parser("group", help="Group management")
    group_subparsers = group_parser.add_subparsers(dest="group_action", required=True)
    group_create_parser = group_subparsers.add_parser("create", help="Create a group")
    group_create_parser.add_argument("group_id", help="Group id (a-z, 0-9, . _ -)")
    group_create_parser.add_argument(
        "--kind", default="group",
        help="Free-text label (family, team, ...); display only",
    )
    group_create_parser.add_argument("--name", help="Display name (default: the id)")
    group_create_parser.add_argument("--owner", dest="owners", action="append", required=True,
                                     help="Initial owner (repeat for multiple owners)")
    group_update_parser = group_subparsers.add_parser("update", help="Update group metadata")
    group_update_parser.add_argument("group_id")
    group_update_parser.add_argument("--revision", type=int, required=True)
    group_update_parser.add_argument("--name")
    group_update_parser.add_argument("--kind")
    group_storage_parser = group_subparsers.add_parser("ensure-storage", help="Retry group directory seeding")
    group_storage_parser.add_argument("group_id")
    group_list_parser = group_subparsers.add_parser("list", help="List groups")
    group_list_parser.add_argument("--all", action="store_true",
                                   help="Include archived groups")
    group_show_parser = group_subparsers.add_parser(
        "show", help="Show a group, its members and its membership history",
    )
    group_show_parser.add_argument("group_id")
    group_add_parser = group_subparsers.add_parser("add-member", help="Add a member")
    group_add_parser.add_argument("group_id")
    group_add_parser.add_argument("user_id")
    group_add_parser.add_argument("--role", choices=list(db.GROUP_ROLES),
                                  default="member")
    group_add_parser.add_argument("--revision", type=int, required=True)
    group_add_parser.add_argument("--acknowledge-history", action="store_true",
                                  help="New members can read existing group memory")
    group_add_parser.add_argument("--replacement-owner")
    group_remove_parser = group_subparsers.add_parser(
        "remove-member", help="End a membership (the history is kept)",
    )
    group_remove_parser.add_argument("group_id")
    group_remove_parser.add_argument("user_id")
    group_remove_parser.add_argument("--revision", type=int, required=True)
    group_remove_parser.add_argument("--replacement-owner")
    group_archive_parser = group_subparsers.add_parser("archive", help="Archive a group")
    group_archive_parser.add_argument("group_id")
    group_archive_parser.add_argument("--revision", type=int, required=True)
    group_archive_parser.add_argument("--confirm", action="store_true")
    group_kv_get_parser = group_subparsers.add_parser(
        "kv-get", help="Read a value from a group's store",
    )
    group_kv_get_parser.add_argument("group_id")
    group_kv_get_parser.add_argument("namespace")
    group_kv_get_parser.add_argument("key")
    group_kv_list_parser = group_subparsers.add_parser(
        "kv-list", help="List a namespace of a group's store",
    )
    group_kv_list_parser.add_argument("group_id")
    group_kv_list_parser.add_argument("namespace")

    job_parser = subparsers.add_parser("job", help="Scheduled jobs and briefings")
    job_subparsers = job_parser.add_subparsers(dest="job_action", required=True)
    job_run_parser = job_subparsers.add_parser(
        "run", help="Run a user's scheduled job (or --briefing) now",
    )
    job_run_parser.add_argument("user", help="User id")
    job_run_parser.add_argument("name", help="Job name, or briefing name with --briefing")
    job_run_parser.add_argument(
        "--briefing", action="store_true", help="NAME is a briefing, not a CRON.md job",
    )

    # calendar (with subparsers)
    calendar_parser = subparsers.add_parser("calendar", help="Calendar management")
    calendar_subparsers = calendar_parser.add_subparsers(dest="calendar_action", required=True)

    # calendar discover
    calendar_subparsers.add_parser("discover", help="Discover accessible calendars")

    # calendar test
    calendar_test_parser = calendar_subparsers.add_parser("test", help="Test calendar access")
    calendar_test_parser.add_argument("url", help="Calendar URL to test")
    calendar_test_parser.add_argument("--test-write", action="store_true", help="Test write access by creating/deleting a test event")

    # tasks-file (with subparsers)
    tasks_file_parser = subparsers.add_parser("tasks-file", help="TASKS.md file management")
    tasks_file_subparsers = tasks_file_parser.add_subparsers(dest="tasks_file_action", required=True)

    # tasks-file poll
    tasks_file_poll_parser = tasks_file_subparsers.add_parser("poll", help="Poll TASKS.md files for new tasks")
    tasks_file_poll_parser.add_argument("-u", "--user", help="User ID to poll (or all if not specified)")

    # tasks-file status
    tasks_file_status_parser = tasks_file_subparsers.add_parser("status", help="Show TASKS.md file task status")
    tasks_file_status_parser.add_argument("-u", "--user", help="Filter by user")
    tasks_file_status_parser.add_argument("-n", "--limit", type=int, default=20, help="Max tasks to show")

    # kv (with subparsers)
    kv_parser = subparsers.add_parser("kv", help="Key-value store for script state")
    kv_subparsers = kv_parser.add_subparsers(dest="kv_action", required=True)

    _shared_help = "Operate on the cross-user shared_kv store (writes admin-only)"

    # kv get
    kv_get_parser = kv_subparsers.add_parser("get", help="Get a value")
    kv_get_parser.add_argument("namespace", help="Namespace")
    kv_get_parser.add_argument("key", help="Key")
    kv_get_parser.add_argument("-u", "--user", required=True, help="User ID")
    kv_get_parser.add_argument("--shared", action="store_true", help=_shared_help)

    # kv set
    kv_set_parser = kv_subparsers.add_parser("set", help="Set a value (JSON)")
    kv_set_parser.add_argument("namespace", help="Namespace")
    kv_set_parser.add_argument("key", help="Key")
    kv_set_parser.add_argument(
        "value", nargs="?", help="JSON-encoded value (max 128 KiB as an argument)",
    )
    kv_set_parser.add_argument(
        "--value-file",
        help="Read the JSON value from this file instead of the argument",
    )
    kv_set_parser.add_argument("-u", "--user", required=True, help="User ID")
    kv_set_parser.add_argument("--shared", action="store_true", help=_shared_help)

    # kv list
    kv_list_parser = kv_subparsers.add_parser("list", help="List entries in a namespace")
    kv_list_parser.add_argument("namespace", help="Namespace")
    kv_list_parser.add_argument("-u", "--user", required=True, help="User ID")
    kv_list_parser.add_argument(
        "--keys-only", action="store_true",
        help="Return keys and value sizes without the values themselves",
    )
    kv_list_parser.add_argument(
        "--max-value-chars", type=int, default=0,
        help="Truncate each value to N characters (default 0 = whole values)",
    )
    kv_list_parser.add_argument("--shared", action="store_true", help=_shared_help)

    # kv delete
    kv_delete_parser = kv_subparsers.add_parser("delete", help="Delete a key")
    kv_delete_parser.add_argument("namespace", help="Namespace")
    kv_delete_parser.add_argument("key", help="Key")
    kv_delete_parser.add_argument("-u", "--user", required=True, help="User ID")
    kv_delete_parser.add_argument("--shared", action="store_true", help=_shared_help)

    # kv namespaces
    kv_ns_parser = kv_subparsers.add_parser("namespaces", help="List namespaces")
    kv_ns_parser.add_argument("-u", "--user", required=True, help="User ID")
    kv_ns_parser.add_argument("--shared", action="store_true", help=_shared_help)

    # kv shared-status
    kv_status_parser = kv_subparsers.add_parser(
        "shared-status", help="Report whether a user may write shared KV",
    )
    kv_status_parser.add_argument("-u", "--user", required=True, help="User ID")

    # session (with subparsers) — the native brain's per-attempt transcripts
    session_parser = subparsers.add_parser(
        "session", help="Native-brain session logs (transcripts)",
    )
    session_subparsers = session_parser.add_subparsers(
        dest="session_action", required=True,
    )

    session_list_parser = session_subparsers.add_parser(
        "list", help="List session logs, newest first",
    )
    session_list_parser.add_argument("-u", "--user", help="Only this user's logs")
    session_list_parser.add_argument(
        "-t", "--task", type=int, help="Only this task id (every attempt)",
    )
    session_list_parser.add_argument(
        "-n", "--limit", type=int, default=20, help="Max rows (0 = all)",
    )

    session_show_parser = session_subparsers.add_parser(
        "show", help="Render one session log as readable text",
    )
    session_show_parser.add_argument(
        "target", help="Path to a .jsonl log, or a bare task id",
    )
    session_show_parser.add_argument(
        "--attempt", type=int, help="Which attempt, when the target is a task id",
    )
    session_show_parser.add_argument(
        "--no-thinking", action="store_true", help="Omit thinking blocks",
    )
    session_show_parser.add_argument(
        "--full", action="store_true",
        help="Show every record (disables the display cap, not the writer's caps)",
    )
    session_show_parser.add_argument(
        "--max-chars", type=int, default=200_000,
        help="Display cap in characters of record JSON (0 = none)",
    )

    session_tail_parser = session_subparsers.add_parser(
        "tail", help="Follow a live session log",
    )
    session_tail_parser.add_argument(
        "target", help="Path to a .jsonl log, or a bare task id",
    )
    session_tail_parser.add_argument(
        "--attempt", type=int, help="Which attempt, when the target is a task id",
    )
    session_tail_parser.add_argument(
        "-n", "--lines", type=int, default=20,
        help="How many existing records to print first (0 = all)",
    )
    session_tail_parser.add_argument(
        "--no-follow", action="store_true", help="Print and exit rather than following",
    )
    session_tail_parser.add_argument(
        "--interval", type=float, default=0.5, help="Poll interval in seconds",
    )
    # Bounded polling, so the follow loop is reachable from a test without one
    # sitting in a terminal deciding when it has seen enough.
    session_tail_parser.add_argument("--poll-limit", type=int, default=None,
                                     help=argparse.SUPPRESS)

    session_stats_parser = session_subparsers.add_parser(
        "stats", help="Count and size the logs, split by user",
    )
    session_stats_parser.add_argument(
        "--days", type=int, default=0, help="Only files written in the last N days",
    )

    # chat (with subparsers)
    chat_parser = subparsers.add_parser("chat", help="Web chat room maintenance")
    chat_subparsers = chat_parser.add_subparsers(dest="chat_action", required=True)
    chat_backfill_parser = chat_subparsers.add_parser(
        "backfill-history",
        help="Recover dormant rooms' transcripts from the Talk message cache",
    )
    chat_backfill_parser.add_argument(
        "-t", "--token", help="Single room token (default: all Talk-origin rooms)",
    )

    # money (with subparsers)
    from istota import cli_money
    cli_money.add_subparser(subparsers)

    # devbox (with subparsers)
    devbox_parser = subparsers.add_parser("devbox", help="The per-user development containers")
    devbox_subparsers = devbox_parser.add_subparsers(dest="devbox_action", required=True)
    compose_file_parser = devbox_subparsers.add_parser(
        "compose-file",
        help="Print compose.devbox.yml: one devbox service per [devbox] users entry",
    )
    compose_file_parser.add_argument(
        "--state-dir", metavar="PATH",
        help="The host directory bound at /data; the repos are mounted from a volume over it",
    )

    # memory (with subparsers)
    memory_parser = subparsers.add_parser("memory", help="Maintain the memory search index and the facts")
    memory_subparsers = memory_parser.add_subparsers(dest="memory_action", required=True)
    memory_purge = memory_subparsers.add_parser(
        "purge-program-output",
        help="Find conversation chunks holding a skill's or a command's output; "
             "delete them with --apply",
    )
    memory_purge.add_argument(
        "--apply", action="store_true",
        help="Delete what matched. Without it nothing is written",
    )
    memory_purge.add_argument(
        "--samples", type=int, default=3, help="Chunk heads to print per arm (default 3)",
    )

    memory_compact = memory_subparsers.add_parser(
        "compact",
        help="Show the empty space in the database file; give it back to the disk with --apply "
             "(exit 0 done or reported, 1 failed, 2 refused)",
    )
    memory_compact.add_argument(
        "--apply", action="store_true",
        help="Rebuild and shrink the file, with the daemon stopped. Without it nothing is written",
    )

    memory_review = memory_subparsers.add_parser(
        "review-facts",
        help="Have the model look at a user's old facts and write a plan of what to end; "
             "end what is left in the plan with --apply",
    )
    memory_review.add_argument("--user", "-u", required=True, help="User ID")
    memory_review_action = memory_review.add_mutually_exclusive_group(required=True)
    memory_review_action.add_argument(
        "--plan", metavar="FILE", help="Write the plan to this new file. No fact is changed",
    )
    memory_review_action.add_argument(
        "--apply", metavar="FILE", help="End the facts this plan names, where they are unchanged",
    )
    memory_review.add_argument(
        "--limit", type=int, metavar="N", help="With --plan: look at the N oldest facts only",
    )

    # workspace (with subparsers)
    ws_parser = subparsers.add_parser(
        "workspace", help="Move a mounted workspace onto local storage (docs/how-to/install/move-to-a-local-workspace.md)",
    )
    ws_subparsers = ws_parser.add_subparsers(dest="workspace_action", required=True)
    ws_localize = ws_subparsers.add_parser(
        "localize",
        help="Copy the workspace from the mount to a local tree (exit 0 copied, 1 refused, "
             "2 copied with skipped entries, 3 stopped on an I/O error)",
    )
    ws_localize.add_argument("--from", dest="source", required=True, help="The mounted workspace (the configured one)")
    ws_localize.add_argument("--to", dest="destination", required=True, help="The local tree to copy into")
    ws_localize.add_argument("--dry-run", action="store_true", help="Walk and report; write nothing but the report")
    ws_localize.add_argument("--resume", action="store_true",
                             help="Continue an earlier copy: a destination file of equal size and mtime is kept")
    ws_localize.add_argument("--check", action="store_true",
                             help="Only say whether the copy would start (exit 0) or is refused (1); write nothing")
    ws_localize.add_argument("--report", help="Where the JSON report goes (default: beside the destination)")
    ws_localize.add_argument(
        "--scheduler-stopped", action="store_true",
        help="No writer is running (daemon, web and whatsapp-baileys stopped). Required unless --dry-run",
    )
    ws_config = ws_subparsers.add_parser(
        "localize-config",
        help="Point config.toml at a local workspace, keeping config.toml.pre-localize (exit 0, or 1 refused)",
    )
    ws_config.add_argument("--workspace", default="/data/workspace", help="The local workspace path")
    ws_config.add_argument("--check", action="store_true",
                           help="Only say whether the config can be moved (exit 0) or is refused (1); write nothing")
    ws_note = ws_subparsers.add_parser(
        "moved-note",
        help="Write MOVED.md into each user's bot folder on the old workspace, once the config no longer "
             "names it (exit 0, 1 refused, 2 some users got none)",
    )
    ws_note.add_argument("--from", dest="source", required=True, help="The tree the workspace moved off")
    ws_note.add_argument("--remove", action="store_true",
                         help="Remove the notes a move wrote instead; a user's own MOVED.md is left")
    ws_reindex = ws_subparsers.add_parser(
        "reindex",
        help="Reindex every user's memory files on the workspace, then drop index rows under the old root",
    )
    ws_reindex.add_argument("--forget-root", required=True, help="The workspace root the files were indexed under")

    # nextcloud (with subparsers)
    nc_parser = subparsers.add_parser("nextcloud", help="Nextcloud server operations")
    nc_subparsers = nc_parser.add_subparsers(dest="nextcloud_action", required=True)
    nc_caps_parser = nc_subparsers.add_parser(
        "capabilities", help="What the configured Nextcloud server supports",
    )
    nc_caps_parser.add_argument("--raw", action="store_true", help="Full capabilities payload")
    nc_caps_parser.add_argument(
        "--check",
        default=None,
        help="Comma list of dotted feature names; exits non-zero if any is missing",
    )
    nc_rooms_parser = nc_subparsers.add_parser(
        "provision-rooms",
        help="Create a user's default Talk rooms and seed log/alerts channels",
    )
    nc_rooms_parser.add_argument("--user", required=True, help="Nextcloud user id")
    nc_rooms_parser.add_argument(
        "--room",
        action="append",
        default=None,
        help="Room name to provision; repeatable (default: general, logs, alerts)",
    )
    nc_rooms_parser.add_argument(
        "--no-seed",
        action="store_true",
        help="Create the rooms but don't write log_channel/alerts_channel",
    )
    nc_rooms_parser.add_argument(
        "--reseed",
        action="store_true",
        help="Re-point log_channel/alerts_channel at these rooms, overwriting what's set",
    )
    nc_rooms_parser.add_argument(
        "--adopt",
        action="append",
        default=None,
        metavar="NAME=TOKEN",
        help="Record an existing Talk room as the provisioned one and exit; "
             "repeatable. Use it to point the record at a room you renamed",
    )
    nc_rooms_parser.add_argument("--json", action="store_true", help="Machine-readable output")

    # bot-icon (with subparsers)
    bot_icon_parser = subparsers.add_parser(
        "bot-icon", help="The deployment's bot icon in the web UI",
    )
    bot_icon_subparsers = bot_icon_parser.add_subparsers(
        dest="bot_icon_action", required=True,
    )
    bot_icon_set_parser = bot_icon_subparsers.add_parser(
        "set", help="Store an image file as the bot icon (idempotent by content)",
    )
    bot_icon_set_parser.add_argument("path", help="Path to a JPEG, PNG, WebP, GIF or HEIC")
    bot_icon_subparsers.add_parser("clear", help="Remove the bot icon, back to the Istota logo")
    bot_icon_subparsers.add_parser("show", help="Show what is stored, never the bytes")

    # whatsapp
    whatsapp_parser = subparsers.add_parser(
        # Not "Cloud API" any more: `pair` belongs to the other adapter, and
        # the two billing verbs are the Cloud-only ones.
        "whatsapp", help="WhatsApp surface operations",
    )
    whatsapp_subparsers = whatsapp_parser.add_subparsers(
        dest="whatsapp_action", required=True,
    )
    whatsapp_pair_parser = whatsapp_subparsers.add_parser(
        "pair",
        help="Link this deployment's WhatsApp number by scanning a QR code",
    )
    whatsapp_pair_parser.add_argument(
        "--reset",
        action="store_true",
        help=(
            "Move the current session to a timestamped sibling directory and "
            "pair again. Nothing is deleted. Where a bridge is running this "
            "re-pairs even a working session, so it asks for a typed "
            "confirmation first; where none is, it moves the session aside "
            "only if the sidecar reports it cannot be used"
        ),
    )
    whatsapp_restore_parser = whatsapp_subparsers.add_parser(
        "restore-session",
        help=(
            "Put an archived WhatsApp session back, parking the live one "
            "beside it"
        ),
    )
    whatsapp_restore_parser.add_argument(
        "--date",
        metavar="STAMP",
        help=(
            "Restore the archive with this timestamp (as `--list` prints it) "
            "rather than the newest one holding a session"
        ),
    )
    whatsapp_restore_parser.add_argument(
        "--list",
        action="store_true",
        dest="list_archives",
        help="List the archives and change nothing",
    )
    whatsapp_subparsers.add_parser(
        "billing-status",
        help="Report the billable circuit breaker without changing it",
    )
    whatsapp_subparsers.add_parser(
        "billing-unblock",
        help=(
            "Clear the billable circuit breaker after checking Meta billing"
        ),
    )

    # experimental
    exp_parser = subparsers.add_parser("experimental", help="Experimental feature flags")
    exp_subparsers = exp_parser.add_subparsers(dest="experimental_action", required=True)
    exp_subparsers.add_parser("list", help="List known feature flags with on/off status")
    return parser


def main():
    try:
        _main()
    except sqlite3.OperationalError as exc:
        if not is_locked_error(exc):
            raise
        logging.getLogger("istota.cli").debug("database locked", exc_info=True)
        print(
            "Error: a database is locked by another process, so the command stopped. "
            "Try again when that process has finished.",
            file=sys.stderr,
        )
        sys.exit(1)


def _main():
    # `istota migrate import-bare-metal …` belongs to the module, whose own
    # `--config` names the file it writes rather than the one to load. Peeled
    # off the raw argv before either parser can take an option from it.
    argv = sys.argv[1:]
    if argv[:2] == ["migrate", "import-bare-metal"]:
        from istota.maintenance import bare_metal_import

        sys.exit(bare_metal_import.main(argv[2:]))
    if argv[:2] == ["migrate", "workspace-paths"]:
        from istota.maintenance import workspace_paths

        sys.exit(workspace_paths.main(argv[2:]))
    if argv[:2] == ["migrate", "import-standalone"]:
        from istota.maintenance import standalone_import

        sys.exit(standalone_import.main(argv[2:]))
    if argv[:2] == ["migrate", "restore-workspace"]:
        from istota.maintenance import workspace_restore

        sys.exit(workspace_restore.main(argv[2:]))
    if argv[:2] == ["migrate", "role-vars"]:
        from istota.maintenance import role_vars

        sys.exit(role_vars.main(argv[2:]))

    # `istota money <op> …` forwards operational commands verbatim to the money
    # Click tree. argparse REMAINDER can't capture a leading option (e.g.
    # `money list -u U`), so peel those off before the strict parse_args().
    # The globals are read only up to the first word: `-c` after it is the
    # subcommand's own (`money work add -c CLIENT`).
    from istota import cli_money
    _pre = argparse.ArgumentParser(add_help=False)
    _pre.add_argument("-c", "--config")
    _pre.add_argument("-v", "--verbose", action="store_true")
    _pre.add_argument("rest", nargs=argparse.REMAINDER)
    _known, _unknown = _pre.parse_known_args()
    _rest = [] if _unknown else _known.rest
    if len(_rest) >= 2 and _rest[0] == "money" and cli_money.is_operational(_rest[1]):
        config = load_config(Path(_known.config) if _known.config else None)
        setup_logging(config, verbose=_known.verbose, quiet_console=True)
        rc = cli_money.dispatch_operational(_rest[1], _rest[2:], config)
        sys.exit(rc or 0)

    # `istota briefings <group> …` — the unified briefings tree (schedule +
    # blocks/sources/archive). Peeled here (like `money`) so cli_briefings owns
    # the whole subtree with its own nested argparse.
    if len(_rest) >= 1 and _rest[0] == "briefings":
        from istota import cli_briefings
        config = load_config(Path(_known.config) if _known.config else None)
        setup_logging(config, verbose=_known.verbose, quiet_console=True)
        rc = cli_briefings.dispatch(_rest[1:], config)
        sys.exit(rc or 0)

    parser = build_parser()
    args = parser.parse_args()

    # argparse cannot express this one: `--whatsapp-number` and
    # `--whatsapp-bsuid` are the documented explicit-enrollment pair, so the
    # BSUID flag cannot join the mutually exclusive group that holds the two
    # destructive flags. `parser.error` keeps the exit status and the shape of
    # every other conflicting-flag refusal.
    if getattr(args, "command", None) == "user" and getattr(args, "user_action", None) == "ensure":
        if args.whatsapp_bsuid and (
            args.clear_whatsapp or args.reset_whatsapp_identity or args.confirm_whatsapp_number
        ):
            parser.error(
                "--whatsapp-bsuid cannot be combined with --clear-whatsapp, "
                "--reset-whatsapp-identity or --confirm-whatsapp-number"
            )

    # Load config and setup logging (except for init/setup/apply, which don't need — or
    # may pre-date — a config file).
    pre_init = args.command == "devbox" and getattr(args, "devbox_action", None) == "compose-file"
    if args.command not in ("init", "setup", "apply", "snapshot", "migrate") and not pre_init:
        config = load_config(Path(args.config) if args.config else None)
        # These two run tasks, so their console is a log.
        setup_logging(config, verbose=args.verbose, quiet_console=args.command not in ("serve", "run"))

    commands = {
        "push": cmd_push,
        "apply": cmd_apply,
        "snapshot": cmd_snapshot,
        "migrate": cmd_migrate,
        "init": cmd_init,
        "doctor": cmd_doctor,
        "local-models": cmd_local_models,
        "cli-auth": cmd_cli_auth,
        "task": cmd_task,
        "run": cmd_run,
        "list": cmd_list,
        "usage": cmd_usage,
        "show": cmd_show,
        "resource": cmd_resource,
        "briefing": cmd_briefing,
        "secret": cmd_secret,
        "auth": cmd_auth,
        "egress": cmd_egress,
        "traffic": cmd_traffic,
        "web": cmd_web,
        "email": cmd_email,
        "repl": cmd_repl,
        "serve": cmd_serve,
        "setup": cmd_setup,
    }

    if args.command == "user":
        user_commands = {
            "list": cmd_user_list,
            "lookup": cmd_user_lookup,
            "init": cmd_user_init,
            "status": cmd_user_status,
            "ensure": cmd_user_ensure,
            "show": cmd_user_show,
            "remove": cmd_user_remove,
        }
        user_commands[args.user_action](args)
    elif args.command == "group":
        group_commands = {
            "create": cmd_group_create,
            "update": cmd_group_update,
            "ensure-storage": cmd_group_ensure_storage,
            "list": cmd_group_list,
            "show": cmd_group_show,
            "add-member": cmd_group_add_member,
            "remove-member": cmd_group_remove_member,
            "archive": cmd_group_archive,
            "kv-get": cmd_group_kv_get,
            "kv-list": cmd_group_kv_list,
        }
        group_commands[args.group_action](args)
    elif args.command == "job":
        {"run": cmd_job_run}[args.job_action](args)
    elif args.command == "calendar":
        calendar_commands = {
            "discover": cmd_calendar_discover,
            "test": cmd_calendar_test,
        }
        calendar_commands[args.calendar_action](args)
    elif args.command == "tasks-file":
        tasks_file_commands = {
            "poll": cmd_tasks_file_poll,
            "status": cmd_tasks_file_status,
        }
        tasks_file_commands[args.tasks_file_action](args)
    elif args.command == "kv":
        kv_commands = {
            "get": cmd_kv_get,
            "set": cmd_kv_set,
            "list": cmd_kv_list,
            "delete": cmd_kv_delete,
            "namespaces": cmd_kv_namespaces,
            "shared-status": cmd_kv_shared_status,
        }
        kv_commands[args.kv_action](args)
    elif args.command == "session":
        session_commands = {
            "list": cmd_session_list,
            "show": cmd_session_show,
            "tail": cmd_session_tail,
            "stats": cmd_session_stats,
        }
        # A handler returning a non-zero code means it: `show` on a target that
        # resolves to nothing must not exit 0 for a script.
        rc = session_commands[args.session_action](args)
        if rc:
            sys.exit(rc)
    elif args.command == "chat":
        chat_commands = {
            "backfill-history": cmd_chat_backfill_history,
        }
        chat_commands[args.chat_action](args)
    elif args.command == "money":
        rc = cli_money.dispatch(args, config)
        if rc:
            sys.exit(rc)
    elif args.command == "devbox":
        devbox_commands = {
            "compose-file": cmd_devbox_compose_file,
        }
        rc = devbox_commands[args.devbox_action](args)
        if rc:
            sys.exit(rc)
    elif args.command == "memory":
        memory_commands = {
            "purge-program-output": cmd_memory_purge_program_output,
            "compact": cmd_memory_compact,
            "review-facts": cmd_memory_review_facts,
        }
        rc = memory_commands[args.memory_action](args)
        if rc:
            sys.exit(rc)
    elif args.command == "workspace":
        workspace_commands = {
            "localize": cmd_workspace_localize,
            "localize-config": cmd_workspace_localize_config,
            "moved-note": cmd_workspace_moved_note,
            "reindex": cmd_workspace_reindex,
        }
        rc = workspace_commands[args.workspace_action](args)
        if rc:
            sys.exit(rc)
    elif args.command == "nextcloud":
        nextcloud_commands = {
            "capabilities": cmd_nextcloud_capabilities,
            "provision-rooms": cmd_nextcloud_provision_rooms,
        }
        nextcloud_commands[args.nextcloud_action](args)
    elif args.command == "bot-icon":
        bot_icon_commands = {
            "set": cmd_bot_icon_set,
            "clear": cmd_bot_icon_clear,
            "show": cmd_bot_icon_show,
        }
        bot_icon_commands[args.bot_icon_action](args)
    elif args.command == "whatsapp":
        whatsapp_commands = {
            "pair": cmd_whatsapp_pair,
            "restore-session": cmd_whatsapp_restore_session,
            "billing-status": cmd_whatsapp_billing_status,
            "billing-unblock": cmd_whatsapp_billing_unblock,
        }
        # `pair` and `restore-session` are the WhatsApp verbs with a failure an
        # operator's script has to be able to see, so their status is returned
        # rather than discarded. The two billing verbs report through their own
        # output and answer `None`, which reads as success exactly as before.
        result = whatsapp_commands[args.whatsapp_action](args)
        if result:
            sys.exit(result)
    elif args.command == "mail-account":
        mail_account_commands = {
            "list": cmd_mail_account_list,
            "ensure": cmd_mail_account_ensure,
            "set-password": cmd_mail_account_set_password,
            "clear-password": cmd_mail_account_clear_password,
            "remove": cmd_mail_account_remove,
            "test": cmd_mail_account_test,
        }
        mail_account_commands[args.mail_account_action](args)
    elif args.command == "alias":
        alias_commands = {
            "new": cmd_alias_new,
            "list": cmd_alias_list,
            "show": cmd_alias_show,
            "revoke": cmd_alias_revoke,
            "restore": cmd_alias_restore,
            "inbox": cmd_alias_inbox,
            "reply": cmd_alias_reply,
        }
        alias_commands[args.alias_action](args)
    elif args.command == "experimental":
        experimental_commands = {
            "list": cmd_experimental_list,
        }
        experimental_commands[args.experimental_action](args)
    elif args.command == "config-request":
        config_request_commands = {
            "take": cmd_config_request_take,
            "finish": cmd_config_request_finish,
            "mark": cmd_config_request_mark,
        }
        rc = config_request_commands[args.config_request_action](args)
        if rc:
            sys.exit(rc)
    else:
        # A handler that returns a non-zero code means it. Most return None, so
        # this is a no-op for them — but without it a handler's `return 1` is
        # thrown away and the process exits 0, which is a failure a script
        # cannot see. Mirrors the `money` branch above.
        rc = commands[args.command](args)
        if rc:
            sys.exit(rc)


if __name__ == "__main__":
    main()
