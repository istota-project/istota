"""Money accounting operations -- in-process facade.

Invokes the in-tree ``istota.money`` Click CLI in-process. The user's
:class:`UserContext` is resolved up front via :func:`istota.money.resolve_for_user`
against the istota config and injected into Click via ``obj=``. No env-var
marshaling, no subprocess, no HTTP.

Two shapes, and which one a verb takes follows the split the two CLIs already
keep. An accounting operation goes through the Click tree via :func:`_run`,
which is most verbs here. A verb reading or writing the money *config*
calls :mod:`istota.money.config_store` directly against ``ctx.db_path``, the
way ``istota/cli_money.py`` does, because the Click tree exposes no config
commands. Both resolve the user through :func:`_resolve_context`.
"""

import argparse
import json
import os
import sys

from istota.sandbox.host_paths import stage_resolved
from istota.skills._cli import emit as _output, invoke_click, parse_and_resolve, run_skill_cli
from istota.skills._hostpath import NOT_A_PATH, READ, WRITE, host_path


def _unwrap_inner_error(raw: str) -> str:
    """If ``raw`` is itself an ``{"status":"error","error":"..."}``
    envelope, return the inner ``error`` string. Otherwise return
    ``raw`` unchanged. Keeps user-visible messages from gated subcommands
    readable instead of becoming escaped JSON nested inside the facade's
    outer envelope.
    """
    if not raw.startswith("{"):
        return raw
    try:
        inner = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return raw
    if (
        isinstance(inner, dict)
        and inner.get("status") == "error"
        and isinstance(inner.get("error"), str)
    ):
        return inner["error"]
    return raw


def _resolve_context():
    """Resolve this task's money UserContext.

    Returns ``(user_id, istota_config, user_ctx, None)``, or
    ``(None, None, None, error_envelope)``. ``MONEY_USER`` is set by the
    framework from the task's own user_id and is the only thing that decides
    whose data is reached; no verb takes a user as an argument.
    """
    from istota.config import load_config
    from istota.money import UserNotFoundError, resolve_for_user

    user_id = os.environ.get("MONEY_USER", "") or ""
    if not user_id:
        return None, None, None, {"status": "error", "error": "MONEY_USER not set"}

    istota_cfg = load_config()
    try:
        user_ctx = resolve_for_user(user_id, istota_cfg)
    except UserNotFoundError as e:
        return None, None, None, {"status": "error", "error": str(e)}
    return user_id, istota_cfg, user_ctx, None


def _run(args: list[str], *, text_key: str | None = None) -> dict:
    """Resolve the user's UserContext, invoke money.cli.cli, return parsed JSON.

    With ``text_key``, a command that prints text rather than JSON (a CSV)
    answers ``{"status": "ok", text_key: <the text>}``.
    """
    from istota.money import load_user_secrets
    from istota.money.cli import Context, cli

    user_id, istota_cfg, user_ctx, err = _resolve_context()
    if err:
        return err

    from copy import copy
    from pathlib import Path

    obj = Context()
    obj.framework_config = copy(istota_cfg)
    framework_path = os.environ.get("ISTOTA_DB_PATH")
    if framework_path:
        obj.framework_config.db_path = Path(framework_path)
    obj.framework_db_path = obj.framework_config.db_path
    obj.users[user_id] = user_ctx
    obj.activate_user(user_id)
    obj.secrets = load_user_secrets(user_id, istota_cfg) or None

    result = invoke_click(cli, ["-u", user_id, *args], obj)

    if result.exception is not None and not isinstance(result.exception, SystemExit):
        return {"status": "error", "error": f"{type(result.exception).__name__}: {result.exception}"}
    if result.exit_code not in (0, None):
        raw = (result.stdout or f"exit {result.exit_code}").strip()
        return {"status": "error", "error": _unwrap_inner_error(raw)}

    output = (result.stdout or "").strip()
    if not output:
        return {"status": "error", "error": "no output from money CLI"}
    if text_key is not None:
        return {"status": "ok", text_key: result.stdout}
    try:
        return json.loads(output)
    except json.JSONDecodeError:
        return {"status": "error", "error": f"invalid JSON from CLI: {output[:200]}"}


# ---------------------------------------------------------------------------
# Ledger commands
# ---------------------------------------------------------------------------


def cmd_list(args):
    _output(_run(["list"]))


def cmd_check(args):
    cli_args = ["check"]
    if args.ledger:
        cli_args += ["--ledger", args.ledger]
    _output(_run(cli_args))


def cmd_balances(args):
    cli_args = ["balances"]
    if args.ledger:
        cli_args += ["--ledger", args.ledger]
    if args.account:
        cli_args += ["--account", args.account]
    _output(_run(cli_args))


def cmd_query(args):
    cli_args = ["query", args.bql]
    if args.ledger:
        cli_args += ["--ledger", args.ledger]
    _output(_run(cli_args))


def cmd_report(args):
    cli_args = ["report", args.report_type]
    if args.year:
        cli_args += ["--year", str(args.year)]
    if args.ledger:
        cli_args += ["--ledger", args.ledger]
    _output(_run(cli_args))


def cmd_lots(args):
    cli_args = ["lots", args.symbol]
    if args.ledger:
        cli_args += ["--ledger", args.ledger]
    _output(_run(cli_args))


def cmd_wash_sales(args):
    cli_args = ["wash-sales"]
    if args.year:
        cli_args += ["--year", str(args.year)]
    if args.ledger:
        cli_args += ["--ledger", args.ledger]
    _output(_run(cli_args))


# ---------------------------------------------------------------------------
# Transaction commands
# ---------------------------------------------------------------------------


def cmd_backfill_ids(args):
    cli_args = ["backfill-ids"]
    if args.ledger:
        cli_args += ["--ledger", args.ledger]
    _output(_run(cli_args))


def cmd_rename_account(args):
    cli_args = ["rename-account", args.old, args.new]
    if args.ledger:
        cli_args += ["--ledger", args.ledger]
    if args.merge:
        cli_args.append("--merge")
    if args.all_ledgers:
        cli_args.append("--all-ledgers")
    if args.dry_run:
        cli_args.append("--dry-run")
    _output(_run(cli_args))


def cmd_add_transaction(args):
    cli_args = [
        "add-transaction",
        "--date", args.txn_date,
        "--payee", args.payee,
        "--narration", args.narration,
        "--debit", args.debit,
        "--credit", args.credit,
        "--amount", args.amount,
        "--currency", args.currency,
    ]
    if args.ledger:
        cli_args += ["--ledger", args.ledger]
    _output(_run(cli_args))


def cmd_edit_transaction(args):
    cli_args = ["edit-transaction", "--id", args.id]
    if args.old_account:
        cli_args += ["--old-account", args.old_account]
    if args.old_position:
        cli_args += ["--old-position", args.old_position]
    if args.new_date:
        cli_args += ["--date", args.new_date]
    if args.new_payee:
        cli_args += ["--payee", args.new_payee]
    if args.new_narration:
        cli_args += ["--narration", args.new_narration]
    if args.new_account:
        cli_args += ["--account", args.new_account]
    if args.new_position:
        cli_args += ["--position", args.new_position]
    if args.ledger:
        cli_args += ["--ledger", args.ledger]
    _output(_run(cli_args))


def cmd_sync_monarch(args):
    cli_args = ["sync-monarch"]
    if args.dry_run:
        cli_args.append("--dry-run")
    if args.ledger:
        cli_args += ["--ledger", args.ledger]
    if args.no_match_invoices:
        cli_args.append("--no-match-invoices")
    if args.tolerance is not None:
        cli_args += ["--tolerance", str(args.tolerance)]
    _output(_run(cli_args))


def cmd_debug_monarch(args):  # noqa: ARG001
    _output(_run(["debug-monarch"]))


# The category map is config, not a ledger operation, so it goes to
# config_store the way `cli_money` does rather than through the Click tree.


def _map_scope(args) -> str | None:
    """``None`` is the global map, which every profile falls back to."""
    return None if args.global_scope else args.profile


def cmd_monarch_category_map_list(args):
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store

    profile = _map_scope(args)
    try:
        mapping = config_store.get_category_map(ctx.db_path, profile)
    except ValueError as exc:
        _output({"status": "error", "error": str(exc)})
        return
    _output({
        "status": "ok",
        "profile": profile or "__global__",
        "mapping": mapping,
    })


def cmd_monarch_category_map_set(args):
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store

    profile = _map_scope(args)
    try:
        state = config_store.set_category_map_entry(
            ctx.db_path, profile, args.category, args.account,
        )
    except ValueError as exc:
        _output({"status": "error", "error": str(exc)})
        return
    _output({
        "status": "ok",
        "state": state,
        "profile": profile or "__global__",
        "category": args.category,
        "account": args.account,
    })


def cmd_tax_pattern_list(args):  # noqa: ARG001
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store

    _output({"status": "ok", "patterns": config_store.list_tax_patterns(ctx.db_path)})


def cmd_tax_accounts(args):
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store
    from istota.money.core.tax import se_accounts_view

    name, path, reason = config_store.resolve_tax_ledger(ctx.db_path, ctx.ledgers)
    if path is None:
        _output({"status": "error", "error": reason, "ledger": name})
        return
    config = config_store.load_tax(ctx.db_path)
    view = se_accounts_view(path, config, args.year or config.tax_year)
    _output({"status": "ok", "ledger": name, **view})


def cmd_tax_pattern_add(args):
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store

    try:
        state = config_store.add_tax_pattern(ctx.db_path, args.kind, args.pattern)
    except ValueError as exc:
        _output({"status": "error", "error": str(exc)})
        return
    _output({"status": "ok", "state": state, "kind": args.kind, "pattern": args.pattern})


def cmd_tax_pattern_remove(args):
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store

    try:
        removed = config_store.remove_tax_pattern(ctx.db_path, args.kind, args.pattern)
    except ValueError as exc:
        _output({"status": "error", "error": str(exc)})
        return
    _output({
        "status": "ok",
        "state": "removed" if removed else "noop",
        "kind": args.kind,
        "pattern": args.pattern,
    })


# ---------------------------------------------------------------------------
# Transaction rules and categories
#
# The model-facing front end over `config_store`'s rule accessors, beside the
# HTTP routes, the web section and `istota money rules`. `set` takes the
# `--when` / `--then` grammar of `istota.money.rule_clauses`, the same parser
# the operator CLI uses, so a refusal names the clause by position on both.
#
# What this surface owes the others: the same validation, which it gets by
# calling the same accessors, and messages that never carry a condition value,
# a payee or an account. A skill error is returned to the model verbatim and
# lands in a Talk room; `rules.validate_rule_v2` and `rule_clauses` answer with
# a field path and a constraint for that reason.
# ---------------------------------------------------------------------------


def _rule_changes(args) -> dict:
    """The scalar rule fields this argv names, and only those.

    An unset flag is omitted rather than sent as a default, because `set --id`
    keeps what the caller said nothing about.
    """
    changes = {
        key: getattr(args, key)
        for key in ("source", "name", "priority", "note", "hint")
        if getattr(args, key, None) is not None
    }
    if args.enabled is not None:
        changes["enabled"] = args.enabled
    return changes


def cmd_transaction_rules_list(args):
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store

    try:
        rules = config_store.list_transaction_rules(
            ctx.db_path, source=args.source, q=args.search or None,
            origin=args.origin, include_disabled=not args.enabled_only,
        )
    except config_store.RulesNotMigratedError as exc:
        _output({"status": "error", "error": str(exc)})
        return
    _output({"status": "ok", "rules": rules})


def cmd_transaction_rules_set(args):
    """Write one rule: create without ``--id``, change one with it.

    Not an upsert. A second create with conditions another rule already has
    is refused, and the refusal names that rule's id, which is the id to pass
    to ``--id``.
    """
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import rule_clauses

    if args.rule_id is None and args.source is None:
        # `''` is "any source", so an omitted one would be the widest scope
        # arrived at by saying nothing. `routes` refuses the same thing.
        _output({
            "status": "error",
            "error": "send --source explicitly; '' is the any-source value",
        })
        return
    try:
        rule = rule_clauses.write_rule(
            ctx.db_path, args.rule_id, when=args.when, then=args.then,
            changes=_rule_changes(args),
        )
    except ValueError as exc:
        _output({"status": "error", "error": str(exc)})
        return
    if rule is None:
        _output({"status": "error", "error": f"no rule with id {args.rule_id}"})
        return
    state = "created" if args.rule_id is None else "updated"
    _output({"status": "ok", "state": state, "rule": rule})


def cmd_transaction_rules_delete(args):
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store

    try:
        removed = config_store.delete_transaction_rule(ctx.db_path, args.rule_id)
    except ValueError as exc:
        _output({"status": "error", "error": str(exc)})
        return
    _output({
        "status": "ok", "state": "removed" if removed else "noop", "id": args.rule_id,
    })


def cmd_transaction_rules_test(args):
    """Classify a made-up transaction and book it for one ledger, with the
    per-rule trace the web section shows."""
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import rule_clauses
    from istota.money.core import rules as rule_engine
    from istota.money.core.transactions import run_rule_test

    try:
        txn = rule_engine.rule_test_transaction(rule_clauses.rule_test_fields(args))
        report = run_rule_test(
            ctx.db_path, txn, ledger=args.ledger, source=args.source, ledgers=ctx.ledgers or (),
        )
    except ValueError as exc:
        _output({"status": "error", "error": str(exc)})
        return
    _output({"status": "ok", **report})


def cmd_transaction_rules_apply(args):
    """The web editor's "apply to imported rows": a dry run without `--confirm`."""
    from istota.money import intake_ops

    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    def _apply():
        answer = intake_ops.apply_rule(
            ctx, args.rule_id, dry_run=args.confirm is None, include_user=args.include_user,
            limit=args.limit, offset=args.offset, token=args.confirm,
        )
        if answer is None:
            raise LookupError(f"no rule with id {args.rule_id}")
        return answer

    answer = _intake(_apply)
    if answer is not None:
        _output({"status": "ok", **answer})


def cmd_categories_list(args):
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store

    _output({
        "status": "ok",
        "categories": config_store.list_categories(
            ctx.db_path, include_archived=not args.active_only,
        ),
    })


def _store_error(exc: Exception) -> dict:
    """A store refusal as an envelope, with what it points at.

    ``field`` is the path a `ValueError` names; an `InUseError` adds the rules
    (and ledger routes) still naming the row, so the model can go to them.
    """
    from istota.money import config_store

    envelope = {"status": "error", "error": str(exc)}
    field = getattr(exc, "field", None)
    if field:
        envelope["field"] = field
    if isinstance(exc, config_store.InUseError):
        envelope["rule_ids"] = exc.rule_ids
        if exc.ledgers:
            envelope["ledgers"] = exc.ledgers
    return envelope


def cmd_transaction_rules_preview(args):
    """How many stored rows these conditions match, before saving."""
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import rule_clauses

    try:
        answer = rule_clauses.preview_rule(
            ctx.db_path, source=args.source, when=args.when,
            limit=args.limit, offset=args.offset, since=args.since, ledgers=ctx.ledgers,
        )
    except ValueError as exc:
        _output({"status": "error", "error": str(exc)})
        return
    _output({"status": "ok", **answer})


def cmd_transaction_rules_coverage(args):
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money.core.transactions import rule_coverage

    try:
        answer = rule_coverage(
            ctx.db_path, field=args.field, limit=args.limit, profile=args.profile,
        )
    except ValueError as exc:
        _output({"status": "error", "error": str(exc)})
        return
    _output({"status": "ok", **answer})


def cmd_categories_add(args):
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store
    from istota.money.core import categories as category_model

    try:
        fields = {
            "name": args.name, "group_name": args.group, "kind": args.kind,
            "ledger_accounts": category_model.parse_ledger_account_flags(args.ledger_account),
        }
        account = args.account
        if account is None:
            account = category_model.suggest_account(args.kind, args.group, args.name)
        if account is not None:
            fields["account"] = account
        if args.note is not None:
            fields["note"] = args.note
        category = config_store.create_category(ctx.db_path, **fields)
    except ValueError as exc:
        _output(_store_error(exc))
        return
    _output({"status": "ok", "state": "created", "category": category})


def cmd_categories_update(args):
    """Change what the argv names; everything else keeps its stored value."""
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store
    from istota.money.core import categories as category_model

    missing = {"status": "error", "error": f"no category with id {args.category_id}"}
    current = config_store.get_category(ctx.db_path, args.category_id)
    if current is None:
        _output(missing)
        return
    fields = {
        key: getattr(args, flag)
        for flag, key in (("name", "name"), ("group", "group_name"), ("kind", "kind"),
                          ("account", "account"), ("note", "note"))
        if getattr(args, flag) is not None
    }
    try:
        if args.ledger_account or args.clear_ledger_account:
            fields["ledger_accounts"] = category_model.changed_ledger_accounts(
                current["ledger_accounts"], args.ledger_account, args.clear_ledger_account,
            )
        category = config_store.update_category(ctx.db_path, args.category_id, **fields)
    except ValueError as exc:
        _output(_store_error(exc))
        return
    if category is None:
        _output(missing)
        return
    _output({"status": "ok", "state": "updated", "category": category})


def cmd_categories_archive(args):
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store

    category = config_store.archive_category(
        ctx.db_path, args.category_id, archived=not args.undo,
    )
    if category is None:
        _output({"status": "error", "error": f"no category with id {args.category_id}"})
        return
    state = "unarchived" if args.undo else "archived"
    _output({"status": "ok", "state": state, "category": category})


def cmd_categories_delete(args):
    """Refused while a rule uses the category; the refusal names those rules."""
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store

    try:
        removed = config_store.delete_category(ctx.db_path, args.category_id)
    except config_store.InUseError as exc:
        _output(_store_error(exc))
        return
    _output({
        "status": "ok", "state": "removed" if removed else "noop", "id": args.category_id,
    })


def cmd_categories_import_accounts(args):
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store

    try:
        created, skipped = config_store.import_categories_from_ledger(
            ctx.db_path, ctx.ledgers or [], args.ledger, args.accounts,
        )
    except (config_store.LedgerNotFoundError, config_store.LedgerUnreadableError,
            ValueError) as exc:
        _output(_store_error(exc))
        return
    _output({"status": "ok", "created": created, "skipped": skipped})


def cmd_tags_list(args):
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store

    _output({
        "status": "ok",
        "tags": config_store.list_tags(ctx.db_path, include_archived=not args.active_only),
    })


def cmd_tags_add(args):
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store

    named = {"name": args.name, "color": args.color, "description": args.description}
    try:
        tag = config_store.create_tag(
            ctx.db_path, **{key: value for key, value in named.items() if value is not None},
        )
    except ValueError as exc:
        _output(_store_error(exc))
        return
    _output({"status": "ok", "state": "created", "tag": tag})


def _change_tag(args, fields: dict, state: str) -> None:
    from istota.money import config_store, intake_ops

    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    try:
        tag = config_store.get_tag_by_name(ctx.db_path, args.name)
        if tag is None:
            _output({"status": "error", "error": f"no tag named {args.name}"})
            return
        answer = intake_ops.update_tag(ctx, tag["id"], **fields)
    except intake_ops.ImportBusy as exc:
        _output({"status": "error", "error": str(exc), "busy": True})
        return
    except ValueError as exc:
        _output(_store_error(exc))
        return
    if answer["tag"] is None:
        _output({"status": "error", "error": f"no tag named {args.name}"})
        return
    _output({"status": "ok", "state": state, "tag": answer["tag"],
             "booking": answer["booking"], "entries": answer["entries"]})


def cmd_tags_update(args):
    """Change what the argv names. A rename carries the rules, routes and
    booked entries that name the tag with it."""
    named = {"name": args.rename, "color": args.color, "description": args.description}
    fields = {k: v for k, v in named.items() if v is not None}
    if not fields:
        _output({"status": "error", "error": "name at least one field to change"})
        return
    _change_tag(args, fields, "updated")


def cmd_tags_archive(args):
    _change_tag(
        args, {"archived": not args.undo}, "unarchived" if args.undo else "archived",
    )


def cmd_tags_delete(args):
    """Refused while a rule adds the tag or a ledger route names it."""
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store

    try:
        tag = config_store.get_tag_by_name(ctx.db_path, args.name)
        removed = tag is not None and config_store.delete_tag(ctx.db_path, tag["id"])
    except ValueError as exc:
        _output(_store_error(exc))
        return
    _output({"status": "ok", "state": "removed" if removed else "noop", "name": args.name})


# Monarch profiles. A profile's include tags are a gate over its sync (with
# any set, a row must carry one); exclude tags are `skip` rules, written with
# `transaction-rules set`, so they have no flag here.


def _profile_with_include_tags(db_path, profile: dict) -> dict:
    from istota.money import config_store

    filters = config_store.get_tag_filters(db_path, profile["name"])
    return {**profile, "include_tags": filters["include"]}


def _find_profile(db_path, name: str) -> dict | None:
    from istota.money import config_store

    return next(
        (p for p in config_store.list_monarch_profiles(db_path) if p["name"] == name), None,
    )


def _profile_fields(args) -> dict:
    return {
        key: getattr(args, key)
        for key in ("ledger", "lookback_days", "default_account", "recategorize_account")
        if getattr(args, key) is not None
    }


def cmd_monarch_profiles_list(args):  # noqa: ARG001
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store

    _output({
        "status": "ok",
        "profiles": [
            _profile_with_include_tags(ctx.db_path, p)
            for p in config_store.list_monarch_profiles(ctx.db_path)
        ],
        "global_include_tags": config_store.get_tag_filters(ctx.db_path, None)["include"],
    })


def cmd_monarch_profiles_add(args):
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store

    try:
        config_store.upsert_monarch_profile(
            ctx.db_path, args.name, create_only=True, **_profile_fields(args),
        )
        for tag in args.include_tag:
            config_store.add_tag_filter(ctx.db_path, args.name, "include", tag)
    except ValueError as exc:
        _output(_store_error(exc))
        return
    profile = _find_profile(ctx.db_path, args.name)
    _output({
        "status": "ok", "state": "created",
        "profile": _profile_with_include_tags(ctx.db_path, profile),
    })


def cmd_monarch_profiles_update(args):
    """Change what the argv names. Not an upsert: an unknown name is refused."""
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store

    if _find_profile(ctx.db_path, args.name) is None:
        _output({"status": "error", "error": f"no monarch profile named {args.name}"})
        return
    try:
        _, state = config_store.upsert_monarch_profile(
            ctx.db_path, args.name, **_profile_fields(args),
        )
        for tag in args.include_tag:
            if config_store.add_tag_filter(ctx.db_path, args.name, "include", tag) != "noop":
                state = "updated"
        for tag in args.drop_include_tag:
            if config_store.remove_tag_filter(ctx.db_path, args.name, "include", tag):
                state = "updated"
    except ValueError as exc:
        _output(_store_error(exc))
        return
    profile = _find_profile(ctx.db_path, args.name)
    _output({
        "status": "ok", "state": state,
        "profile": _profile_with_include_tags(ctx.db_path, profile),
    })


def cmd_monarch_profiles_remove(args):
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store

    removed = config_store.delete_monarch_profile(ctx.db_path, args.name)
    _output({"status": "ok", "state": "removed" if removed else "noop", "name": args.name})


def cmd_import_csv(args):
    cli_args = ["import-csv", args.file, "--account", args.account]
    if args.tag:
        for t in args.tag:
            cli_args += ["--tag", t]
    if args.exclude_tag:
        for t in args.exclude_tag:
            cli_args += ["--exclude-tag", t]
    if args.ledger:
        cli_args += ["--ledger", args.ledger]
    with stage_resolved(args.file) as source:
        cli_args[1] = str(source)
        _output(_run(cli_args))


# ---------------------------------------------------------------------------
# Transaction import and review
#
# Through `istota.money.intake_ops`, the module the web routes and
# `istota money import-file` call. `import-file` stages and previews without
# `--yes` and imports nothing, so the preview is shown to the user first.
# ---------------------------------------------------------------------------

IMPORT_PREVIEW_ROWS = 20


def _task_framework_config(istota_cfg):
    """The config with the framework DB the proxy names, as `_run` builds it."""
    from copy import copy
    from pathlib import Path

    framework = copy(istota_cfg)
    framework_path = os.environ.get("ISTOTA_DB_PATH")
    if framework_path:
        framework.db_path = Path(framework_path)
    return framework


def cmd_import_file(args):
    from pathlib import Path

    from istota.money import intake_ops
    from istota.money.core import intake

    user_id, istota_cfg, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    try:
        mappings = intake_ops.household_mappings(ctx, args.map or [])
    except ValueError as exc:
        _output({"status": "error", "error": str(exc)})
        return
    try:
        with stage_resolved(args.file) as source:
            staged = intake_ops.import_file(
                ctx, source, source=args.source, filename=Path(args.file).name,
                account=args.account, framework_config=istota_cfg, user_id=user_id,
            )
    except intake_ops.NeedsModel as exc:
        _output({"status": "error", "error": str(exc), "columns": list(exc.columns)})
        return
    except intake_ops.AccountRequired as exc:
        _output({"status": "error", "error": str(exc), "account_hint": exc.account_hint})
        return
    except (intake.StagingError, ValueError) as exc:
        _output({"status": "error", "error": str(exc)})
        return
    batch_id = staged["batch_id"]
    preview = intake_ops.preview_summary(
        staged["preview"], rows=max(1, args.limit), offset=args.offset,
    )
    if "conversion" in staged:
        preview["conversion_checks"] = staged["conversion"]["checks"]
    if not args.yes:
        intake_ops.discard(ctx, batch_id)
        _output({
            "status": "ok",
            "committed": False,
            "preview": preview,
            "next": "Show the user this preview. Nothing was imported. While "
                    "offset + limit is below total, run again with --offset to read the "
                    "rest; then run with --yes (and --map for each unmapped account) "
                    "to import.",
        })
        return
    try:
        answer = intake_ops.commit(
            ctx, batch_id, framework_config=_task_framework_config(istota_cfg),
            user_id=user_id, account_mappings=mappings,
        )
    except intake.UnmappedAccountsError as exc:
        intake_ops.discard(ctx, batch_id)
        _output({"status": "error", "error": f"{exc}; map each with --map",
                 "unmapped_accounts": exc.accounts})
        return
    except intake_ops.ImportBusy as exc:
        intake_ops.discard(ctx, batch_id)
        _output({"status": "error", "error": str(exc)})
        return
    except (intake.BatchStateError, ValueError) as exc:
        _output({"status": "error", "error": str(exc)})
        return
    _output({
        "status": "ok",
        "committed": True,
        "batch_id": batch_id,
        "result": answer["result"],
        "classifier_queued": answer["classifier_queued"],
    })


def _intake(fn, *args, **kwargs) -> dict | None:
    """Call an `intake_ops` function; on a refusal print the error envelope and
    answer None.

    The refusals are the ones the web routes turn into 4xx (`routes._INTAKE_ERRORS`),
    and their messages carry ids, ledger names and counts, never a payee or an
    amount, so they are safe to hand back to the model verbatim.
    """
    from istota.money.core import intake

    try:
        return fn(*args, **kwargs)
    except intake.UnmappedAccountsError as exc:
        _output({"status": "error", "error": str(exc), "unmapped_accounts": exc.accounts})
    except (LookupError, ValueError, RuntimeError) as exc:
        _output({"status": "error", "error": str(exc)})
    return None


def _compact_row(row: dict) -> dict:
    """An imported row as a bulk answer carries it: a sync's `booked` shape
    plus the category, not the page's full view."""
    from istota.money.core import intake

    return {**intake.booked_row(row), "category_label": row["category_label"]}


def _bulk_answer(answer: dict) -> dict:
    return {
        "status": "ok",
        "transactions": [_compact_row(row) for row in answer["transactions"]],
        "booking": answer["booking"],
    }


def cmd_review_list(args):
    from istota.money import intake_ops

    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    answer = _intake(
        intake_ops.list_imported, ctx, flag=args.flag, batch_id=args.batch,
        ledger=args.ledger, limit=args.limit, offset=args.offset,
    )
    if answer is not None:
        _output({"status": "ok", **answer})


def cmd_review_summary(args):  # noqa: ARG001
    from istota.money import intake_ops

    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    answer = _intake(intake_ops.summary, ctx)
    if answer is not None:
        _output({"status": "ok", "counts": answer})


def cmd_review_show(args):
    from istota.money import intake_ops

    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    answer = _intake(intake_ops.get_imported, ctx, args.id)
    if answer is not None:
        _output({"status": "ok", "transaction": answer})


def cmd_review_accept(args):
    from istota.money import intake_ops

    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    answer = _intake(intake_ops.accept, ctx, list(dict.fromkeys(args.ids)))
    if answer is not None:
        _output(_bulk_answer(answer))


def cmd_review_book_into(args):
    from istota.money import intake_ops

    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    answer = _intake(intake_ops.book_into, ctx, list(dict.fromkeys(args.ids)), args.ledger)
    if answer is not None:
        _output(_bulk_answer(answer))


def cmd_review_leave_out(args):
    from istota.money import intake_ops

    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    answer = _intake(intake_ops.leave_out, ctx, list(dict.fromkeys(args.ids)), args.ledger)
    if answer is not None:
        _output(_bulk_answer(answer))


def cmd_review_duplicate(args):
    from istota.money import intake_ops

    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    answer = _intake(intake_ops.decide_duplicate, ctx, args.id, args.decision)
    if answer is not None:
        _output({"status": "ok", **answer})


def cmd_review_reset(args):
    from istota.money import intake_ops

    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    answer = _intake(intake_ops.reset, ctx, args.id, args.to)
    if answer is not None:
        _output({"status": "ok", **answer})


def cmd_review_classify_again(args):  # noqa: ARG001
    from istota.money import intake_ops

    user_id, istota_cfg, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    answer = _intake(
        intake_ops.requeue_for_classifier, ctx,
        framework_config=_task_framework_config(istota_cfg), user_id=user_id,
    )
    if answer is not None:
        _output({"status": "ok", **answer})


# ---------------------------------------------------------------------------
# Import accounts (ISSUE-1305)
#
# The web Ledgers page's and `istota money import-accounts`' writes, through
# the same `intake_ops` calls, so saving an account books the rows that waited
# on it and the answer says what happened to them. No `remove` (it cascades the
# account's per-ledger mappings). `--tag` / `--no-tags` are the host CLI's.
# ---------------------------------------------------------------------------


def _import_account_fields(args) -> dict:
    """The import account fields this argv names, and only those."""
    return {
        key: getattr(args, key)
        for key in ("source", "source_account", "label", "starts_on", "ends_on",
                    "monarch_account", "enabled", "replaces", "tags", "currency")
        if getattr(args, key, None) is not None
    }


def _tag_routing(db_path, tags: list[str]) -> dict:
    """Where an account's tags send its rows beyond the ledger taking
    everything: `books`, the unarchived ledgers whose tagged route takes one of
    them, and `unrouted`, the tags no such route takes. The Ledgers page's copy
    is `tagRouting` in `web/src/lib/money/importAccounts.ts`."""
    from istota.money import config_store

    tagged = [
        route for route in config_store.list_ledger_routes(db_path)
        if route["takes"] == "tagged" and not route.get("archived_at")
    ]
    books: list[str] = []
    unrouted: list[str] = []
    for tag in tags:
        taking = [route["ledger"] for route in tagged if route["tag"] == tag]
        if not taking:
            unrouted.append(tag)
        books.extend(name for name in taking if name not in books)
    return {"books": books, "unrouted": unrouted}


def cmd_import_accounts_list(args):
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    from istota.money import config_store

    accounts = config_store.list_import_accounts(ctx.db_path, source=args.source)
    _output({"status": "ok", "import_accounts": accounts})


def cmd_import_accounts_add(args):
    """Create an import account; `--from-row` takes its source and account from
    a stored row, the way Review's mapping card does."""
    from istota.money import intake_ops
    from istota.money.core import categories as category_model

    user_id, istota_cfg, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    fields = _import_account_fields(args)
    if args.from_row is not None:
        txn = _intake(intake_ops.get_imported, ctx, args.from_row)
        if txn is None:
            return
        fields.setdefault("source", txn["source"])
        fields.setdefault("source_account", txn["source_account"])
        if txn["source_account_name"]:
            fields.setdefault("label", txn["source_account_name"])
    if "source" not in fields or "source_account" not in fields:
        # A defaulted source creates an account that matches nothing while
        # the row it was meant for keeps waiting.
        _output({
            "status": "error",
            "error": "send --source and --source-account, or --from-row ID",
        })
        return
    if not args.ledger_account and fields.get("enabled") is not False:
        # Saving clears the waiting rows' flag and counts them booked whether
        # or not a ledger takes them, so an account mapped nowhere loses them.
        _output({
            "status": "error",
            "error": "send at least one --ledger-account LEDGER=ACCOUNT, "
                     "or --disabled for an account not to import",
        })
        return
    try:
        fields["ledgers"] = category_model.parse_ledger_account_flags(args.ledger_account)
        answer = intake_ops.create_import_account(
            ctx, framework_config=_task_framework_config(istota_cfg), user_id=user_id,
            **fields,
        )
    except ValueError as exc:
        _output(_store_error(exc))
        return
    _output({
        "status": "ok", "state": "created", **answer,
        "tag_routing": _tag_routing(ctx.db_path, answer["import_account"]["tags"]),
    })


def cmd_import_accounts_update(args):
    """Change what the argv names; `--ledger-account` sets one ledger's account
    and keeps the others, as `categories update` does."""
    from istota.money import config_store, intake_ops
    from istota.money.core import categories as category_model

    user_id, istota_cfg, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    missing = {"status": "error", "error": f"no import account with id {args.account_id}"}
    current = config_store.get_import_account(ctx.db_path, args.account_id)
    if current is None:
        _output(missing)
        return
    fields = _import_account_fields(args)
    try:
        if args.ledger_account or args.clear_ledger_account:
            fields["ledgers"] = category_model.changed_ledger_accounts(
                current["ledgers"], args.ledger_account, args.clear_ledger_account,
            )
        answer = intake_ops.update_import_account(
            ctx, args.account_id, framework_config=_task_framework_config(istota_cfg),
            user_id=user_id, **fields,
        )
    except ValueError as exc:
        _output(_store_error(exc))
        return
    if answer["import_account"] is None:
        _output(missing)
        return
    _output({
        "status": "ok", "state": "updated", **answer,
        "tag_routing": _tag_routing(ctx.db_path, answer["import_account"]["tags"]),
    })


def cmd_import_batch_list(args):
    from istota.money import intake_ops

    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    answer = _intake(intake_ops.recent_batches, ctx, limit=args.limit)
    if answer is not None:
        _output({"status": "ok", **answer})


def _batch_status(ctx, batch_id: int) -> dict | None:
    from istota.money import intake_ops

    answer = _intake(intake_ops.batch_answer, ctx, batch_id)
    return None if answer is None else answer["batch"]


def cmd_import_batch_show(args):
    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    batch = _batch_status(ctx, args.batch_id)
    if batch is None:
        return
    if not args.rows:
        _output({"status": "ok", "batch": batch})
        return
    from istota.money import intake_ops

    rows = _intake(
        intake_ops.batch_rows, ctx, args.batch_id, limit=args.limit, offset=args.offset,
    )
    if rows is not None:
        _output({"status": "ok", "batch": batch, **rows})


def cmd_import_batch_retry(args):
    from istota.money import intake_ops

    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    answer = _intake(intake_ops.retry, ctx, args.batch_id)
    if answer is not None:
        _output({"status": "ok", **answer})


def cmd_import_batch_undo(args):
    """Without `--yes`, the batch as it stands and nothing changed: an undo
    removes every entry the import booked, so the user sees what first."""
    from istota.money import intake_ops

    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    if not args.yes:
        batch = _batch_status(ctx, args.batch_id)
        if batch is not None:
            _output({
                "status": "ok",
                "undone": False,
                "batch": batch,
                "next": "Show the user this batch. Nothing was undone; run again with "
                        "--yes to remove its entries and rows (rows the user classified "
                        "or edited by hand are kept).",
            })
        return
    answer = _intake(intake_ops.undo, ctx, args.batch_id)
    if answer is not None:
        _output({"status": "ok", "undone": True, **answer})


def _classify_changes(ctx, args) -> dict:
    """The fields a `classify` argv names. Raises `ValueError` for an unknown category."""
    from istota.money import intake_ops

    changes: dict = {}
    if args.category is not None:
        changes["category_id"] = (
            None if args.category.lower() == "none"
            else intake_ops.resolve_category(ctx.db_path, args.category)
        )
    if args.tags is not None:
        changes["tags"] = [t.strip() for t in args.tags.split(",") if t.strip()]
    if args.payee is not None:
        changes["payee"] = args.payee
    if args.notes is not None:
        changes["notes"] = args.notes
    if args.skip is not None:
        changes["skip"] = args.skip
    if args.skip_ledger is not None:
        changes["skip_ledgers"] = args.skip_ledger
    if args.no_split:
        changes["splits"] = []
    elif args.split:
        from istota.money import config_store, rule_clauses

        categories = list(config_store.load_categories(ctx.db_path).values())
        changes["splits"] = [
            rule_clauses.parse_split_part(text, i, categories) for i, text in enumerate(args.split)
        ]
    return changes


def _split_refusals(fn, *, sent: bool = True):
    """`fn`, with a refusal about a split part pointed at its flag (`--split 2: ...`).

    With no `--split` given (`sent` false) an unfit split is the row's stored
    one, so the refusal names the flags that change it rather than a `--split`
    the user never passed.
    """
    from istota.money import rule_clauses
    from istota.money.core.splits import SplitUnfit

    def call(*args):
        try:
            return fn(*args)
        except SplitUnfit as exc:
            if sent:
                raise ValueError(rule_clauses.clause_message(
                    exc, when=False, then=False, splits=True,
                )) from exc
            raise ValueError(
                f"the row's split does not fit: {exc}; change it with --split or clear it with --no-split"
            ) from exc
        except ValueError as exc:
            message = rule_clauses.clause_message(exc, when=False, then=False, splits=True)
            if message == str(exc):
                raise
            raise ValueError(message) from exc

    return call


def cmd_classify(args):
    from istota.money import intake_ops

    _, _, ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    changes = _intake(_split_refusals(_classify_changes), ctx, args)
    if changes is None:
        return
    if not changes:
        _output({"status": "error", "error": "name at least one field to change"})
        return
    fn = intake_ops.preview_reclassify if args.dry_run else intake_ops.reclassify
    answer = _intake(_split_refusals(fn, sent=bool(args.split)), ctx, args.id, changes)
    if answer is not None:
        _output({"status": "ok", **answer})


def cmd_run_scheduled(args):
    cli_args = ["run-scheduled"]
    if args.dry_run:
        cli_args.append("--dry-run")
    if args.skip_monarch:
        cli_args.append("--skip-monarch")
    if args.skip_fx:
        cli_args.append("--skip-fx")
    if args.no_match_invoices:
        cli_args.append("--no-match-invoices")
    if args.tolerance is not None:
        cli_args += ["--tolerance", str(args.tolerance)]
    _output(_run(cli_args))


def cmd_fx_sync(args):
    cli_args = ["fx", "sync"]
    if args.backfill_days is not None:
        cli_args += ["--backfill-days", str(args.backfill_days)]
    _output(_run(cli_args))


def cmd_fx_show(args):
    cli_args = ["fx", "show", "--source", args.source]
    if args.currency:
        cli_args += ["--currency", args.currency]
    if args.date:
        cli_args += ["--date", args.date]
    _output(_run(cli_args))


def cmd_revenue_register(args):
    cli_args = ["revenue-register", "--entity", args.entity]
    if args.year:
        cli_args += ["--year", str(args.year)]
    if args.format == "csv":
        _output(_run([*cli_args, "--format", "csv"], text_key="csv"))
        return
    _output(_run(cli_args))


# ---------------------------------------------------------------------------
# Invoice commands
# ---------------------------------------------------------------------------


def cmd_invoice_generate(args):
    cli_args = ["invoice", "generate"]
    if args.period:
        cli_args += ["--period", args.period]
    if args.client:
        cli_args += ["--client", args.client]
    if args.entity:
        cli_args += ["--entity", args.entity]
    for uid in args.entry or []:
        cli_args += ["--entry", uid]
    if args.dry_run:
        cli_args.append("--dry-run")
    _output(_run(cli_args))


def cmd_invoice_list(args):
    cli_args = ["invoice", "list"]
    if args.client:
        cli_args += ["--client", args.client]
    if args.show_all:
        cli_args.append("--all")
    if args.active:
        cli_args.append("--active")
    _output(_run(cli_args))



def cmd_invoice_review_list(args):
    cli_args = ["invoice", "review", "list"]
    if args.show_all:
        cli_args.append("--all")
    _output(_run(cli_args))


def cmd_invoice_review_settle(args):
    _output(_run(["invoice", "review", "settle", args.ledger_txn_id,
                  "--invoice", args.invoice_number]))


def cmd_invoice_review_dismiss(args):
    _output(_run(["invoice", "review", "dismiss", args.ledger_txn_id]))


def cmd_invoice_match(args):
    cli_args = ["invoice", "match", args.invoice_number]
    if args.ledger_txn_id:
        cli_args.append(args.ledger_txn_id)
    if args.tolerance:
        cli_args += ["--tolerance", str(args.tolerance)]
    _output(_run(cli_args))


def cmd_invoice_matches(args):
    cli_args = ["invoice", "matches"]
    if args.invoice_number:
        cli_args += ["--invoice", args.invoice_number]
    _output(_run(cli_args))


def cmd_invoice_paid(args):
    cli_args = ["invoice", "paid", args.invoice_number, "--date", args.payment_date]
    if args.bank:
        cli_args += ["--bank", args.bank]
    if args.no_post:
        cli_args.append("--no-post")
    if args.ledger:
        cli_args += ["--ledger", args.ledger]
    _output(_run(cli_args))


def cmd_invoice_create(args):
    cli_args = ["invoice", "create", args.client_key]
    if args.service:
        cli_args += ["--service", args.service]
    if args.qty is not None:
        cli_args += ["--qty", str(args.qty)]
    if args.description:
        cli_args += ["--description", args.description]
    if args.entity:
        cli_args += ["--entity", args.entity]
    if args.item:
        for i in args.item:
            cli_args += ["--item", i]
    _output(_run(cli_args))


def cmd_invoice_unpaid(args):
    _output(_run(["invoice", "unpaid", args.invoice_number]))


def cmd_invoice_void(args):
    cli_args = ["invoice", "void", args.invoice_number]
    if args.reason:
        cli_args += ["--reason", args.reason]
    if args.replaced_by:
        cli_args += ["--replaced-by", args.replaced_by]
    if args.force:
        cli_args.append("--force")
    if args.delete_pdf:
        cli_args.append("--delete-pdf")
    _output(_run(cli_args))


def cmd_invoice_record_void(args):
    cli_args = ["invoice", "record-void", args.invoice_number,
                "--client", args.client, "--date", args.date,
                "--total", str(args.total), "--voided-on", args.voided_on]
    if args.entity:
        cli_args += ["--entity", args.entity]
    if args.reason:
        cli_args += ["--reason", args.reason]
    if args.replaced_by:
        cli_args += ["--replaced-by", args.replaced_by]
    if args.was_paid:
        cli_args.append("--was-paid")
    _output(_run(cli_args))


# ---------------------------------------------------------------------------
# Work commands
# ---------------------------------------------------------------------------


def cmd_work_list(args):
    cli_args = ["work", "list"]
    if args.client:
        cli_args += ["--client", args.client]
    if args.period:
        cli_args += ["--period", args.period]
    if args.uninvoiced:
        cli_args.append("--uninvoiced")
    if args.invoiced:
        cli_args.append("--invoiced")
    _output(_run(cli_args))


def cmd_work_add(args):
    cli_args = [
        "work", "add",
        "--date", args.entry_date,
        "--client", args.client,
        "--service", args.service,
    ]
    if args.qty is not None:
        cli_args += ["--qty", str(args.qty)]
    if args.amount is not None:
        cli_args += ["--amount", str(args.amount)]
    if args.discount is not None:
        cli_args += ["--discount", str(args.discount)]
    if args.description:
        cli_args += ["--description", args.description]
    if args.entity:
        cli_args += ["--entity", args.entity]
    if args.separate is not None:
        cli_args.append("--separate" if args.separate else "--no-separate")
    _output(_run(cli_args))


def cmd_work_update(args):
    cli_args = ["work", "update", str(args.entry_id)]
    if args.entry_date is not None:
        cli_args += ["--date", args.entry_date]
    if args.client is not None:
        cli_args += ["--client", args.client]
    if args.service is not None:
        cli_args += ["--service", args.service]
    if args.qty is not None:
        cli_args += ["--qty", str(args.qty)]
    if args.amount is not None:
        cli_args += ["--amount", str(args.amount)]
    if args.discount is not None:
        cli_args += ["--discount", str(args.discount)]
    if args.description is not None:
        cli_args += ["--description", args.description]
    if args.entity is not None:
        cli_args += ["--entity", args.entity]
    if args.separate is not None:
        cli_args.append("--separate" if args.separate else "--no-separate")
    _output(_run(cli_args))


def cmd_work_remove(args):
    _output(_run(["work", "remove", str(args.entry_id)]))


def cmd_work_export(args):
    """Export work entries and invoices, read-only.

    Calls :mod:`istota.money.work_export` directly rather than through the
    Click tree, since what it prints with no ``--out`` is the export, not an
    envelope ``_run`` could parse. ``--out`` is a host path resolved at parse
    (``WRITE``), so ``args.out`` already *is* the resolved path, and the write
    goes through ``write_resolved`` so a link planted after the check is not
    followed.
    """
    from pathlib import Path

    from istota.money import work_export
    from istota.money.work import WorkStoreBlocked, bind_db_path
    from istota.sandbox.host_paths import write_resolved

    _user_id, _cfg, user_ctx, err = _resolve_context()
    if err:
        _output(err)
        return
    if user_ctx.data_dir is None:
        _output({"status": "error", "error": "No data_dir configured"})
        return
    bind_db_path(user_ctx.data_dir, user_ctx.db_path)
    try:
        export = work_export.collect(user_ctx.data_dir, year=args.year)
    except WorkStoreBlocked as exc:
        _output({"status": "error", "error": str(exc)})
        return
    text = work_export.render(export, args.format)
    if not args.out:
        sys.stdout.write(text)
        return
    out = Path(args.out)
    try:
        write_resolved(out, text.encode("utf-8"))
    except OSError as exc:
        _output({"status": "error", "error": f"could not write {out}: {exc.strerror or exc}"})
        return
    _output({
        "status": "ok", "path": str(out), "format": args.format, "year": args.year,
        "entries": len(export.entries), "invoices": len(export.invoices),
    })


# ---------------------------------------------------------------------------
# Portfolio commands
# ---------------------------------------------------------------------------


def cmd_portfolio_import(args):
    cli_args = ["portfolio", "import", args.file]
    if args.source:
        cli_args += ["--source", args.source]
    if args.dry_run:
        cli_args.append("--dry-run")
    if args.replace is not None:
        cli_args += ["--replace", str(args.replace)]
    with stage_resolved(args.file) as source:
        cli_args[2] = str(source)
        _output(_run(cli_args))


def cmd_portfolio_snapshots(args):  # noqa: ARG001
    _output(_run(["portfolio", "snapshots"]))


def cmd_portfolio_summary(args):
    cli_args = ["portfolio", "summary"]
    if args.snapshot is not None:
        cli_args += ["--snapshot", str(args.snapshot)]
    if args.group:
        cli_args += ["--group", args.group]
    _output(_run(cli_args))


def cmd_portfolio_history(args):
    cli_args = ["portfolio", "history"]
    if args.group_by:
        cli_args += ["--group-by", args.group_by]
    if args.group:
        cli_args += ["--group", args.group]
    _output(_run(cli_args))


def cmd_portfolio_diff(args):
    _output(_run(["portfolio", "diff", str(args.older), str(args.newer)]))


def cmd_portfolio_symbol(args):
    _output(_run(["portfolio", "symbol", args.symbol]))


def cmd_portfolio_delete_snapshot(args):
    cli_args = ["portfolio", "delete-snapshot", str(args.snapshot_id)]
    if args.confirmed:
        cli_args.append("--confirmed")
    _output(_run(cli_args))


def cmd_portfolio_accounts(args):
    cli_args = ["portfolio", "accounts"]
    if args.set_group:
        cli_args += ["--set-group", str(args.set_group[0]), args.set_group[1]]
    if args.set_type:
        cli_args += ["--set-type", str(args.set_type[0]), args.set_type[1]]
    if args.exclude is not None:
        cli_args += ["--exclude", str(args.exclude)]
    if args.include is not None:
        cli_args += ["--include", str(args.include)]
    _output(_run(cli_args))


def cmd_portfolio_classifications(args):  # noqa: ARG001
    _output(_run(["portfolio", "classifications"]))


def cmd_portfolio_classify(args):
    cli_args = ["portfolio", "classify", args.symbol, "--asset-class", args.asset_class]
    if args.sub_class:
        cli_args += ["--sub-class", args.sub_class]
    if args.geography:
        cli_args += ["--geography", args.geography]
    _output(_run(cli_args))


def cmd_portfolio_unclassify(args):
    _output(_run(["portfolio", "unclassify", args.symbol]))


def cmd_portfolio_autoclass(args):
    _output(_run(["portfolio", "autoclass"]))


# ---------------------------------------------------------------------------
# CLI parser
# ---------------------------------------------------------------------------


def _add_map_scope(p) -> None:
    """Which map to act on. Required, so a write is never silently global."""
    grp = p.add_mutually_exclusive_group(required=True)
    grp.add_argument("--profile", help="A Monarch profile's own map")
    grp.add_argument("--global", dest="global_scope", action="store_true",
                     help="The global map, which every profile falls back to")


def build_parser():
    # The rule flags are `rule_clauses`', shared with `istota money rules`.
    # Function scope rather than module scope, like every other
    # `istota.money` import in this file: `istota.skills.__init__`
    # star-imports every skill, so a module-level one would put the money
    # package's import time on the import of any skill at all.
    from istota.money import rule_clauses

    parser = argparse.ArgumentParser(
        prog="python -m istota.skills.money",
        description="Money accounting operations",
    )
    sub = parser.add_subparsers(dest="command")

    # --- Ledger commands ---
    sub.add_parser("list", help="List available ledgers")

    p_check = sub.add_parser("check", help="Validate ledger")
    p_check.add_argument("--ledger", "-l", help="Ledger name")

    p_bal = sub.add_parser("balances", help="Show account balances")
    p_bal.add_argument("--ledger", "-l", help="Ledger name")
    p_bal.add_argument("--account", "-a", help="Filter by account pattern")

    p_query = sub.add_parser("query", help="Run a BQL query")
    p_query.add_argument("bql", help="BQL query string")
    p_query.add_argument("--ledger", "-l", help="Ledger name")

    p_report = sub.add_parser("report", help="Generate financial report")
    p_report.add_argument("report_type", choices=["income-statement", "balance-sheet"])
    p_report.add_argument("--year", "-y", type=int, help="Year for report")
    p_report.add_argument("--ledger", "-l", help="Ledger name")

    p_lots = sub.add_parser("lots", help="Show open lots for a security")
    p_lots.add_argument("symbol", help="Security symbol")
    p_lots.add_argument("--ledger", "-l", help="Ledger name")

    p_ws = sub.add_parser("wash-sales", help="Detect wash sale violations")
    p_ws.add_argument("--year", "-y", type=int, help="Year to analyze")
    p_ws.add_argument("--ledger", "-l", help="Ledger name")

    # --- Transaction commands ---
    p_backfill = sub.add_parser("backfill-ids", help="Stamp stable ids on transactions")
    p_backfill.add_argument("--ledger", "-l", help="Ledger name")

    p_rename = sub.add_parser(
        "rename-account", help="Rename an account in a ledger and every money store",
    )
    p_rename.add_argument("old", help="Account to rename (its subaccounts follow)")
    p_rename.add_argument("new", help="New account name, under the same root")
    p_rename.add_argument("--ledger", "-l", help="Ledger name")
    p_rename.add_argument(
        "--merge", action="store_true", help="Merge into NEW when the ledger already has it",
    )
    p_rename.add_argument(
        "--all-ledgers", dest="all_ledgers", action="store_true",
        help="Also rename every other ledger whose files use OLD",
    )
    p_rename.add_argument(
        "--dry-run", dest="dry_run", action="store_true",
        help="Count what would change and write nothing",
    )

    p_add =sub.add_parser("add-transaction", help="Add a transaction")
    p_add.add_argument("--date", "-d", dest="txn_date", required=True, help="Date (YYYY-MM-DD)")
    p_add.add_argument("--payee", "-p", required=True, help="Payee name")
    p_add.add_argument("--narration", "-n", required=True, help="Description")
    p_add.add_argument("--debit", required=True, help="Debit account")
    p_add.add_argument("--credit", required=True, help="Credit account")
    p_add.add_argument("--amount", "-a", required=True, help="Amount, rounded half up to cents")
    p_add.add_argument("--currency", default="USD", help="Currency")
    p_add.add_argument("--ledger", "-l", help="Ledger name")

    p_edit = sub.add_parser("edit-transaction", help="Edit a transaction by stable id")
    p_edit.add_argument("--id", required=True, help="Stable transaction id")
    p_edit.add_argument("--old-account", dest="old_account", help="Posting account to edit")
    p_edit.add_argument("--old-position", dest="old_position", help="Posting amount to edit")
    p_edit.add_argument("--date", "-d", dest="new_date", help="New date (YYYY-MM-DD)")
    p_edit.add_argument("--payee", "-p", dest="new_payee", help="New payee")
    p_edit.add_argument("--narration", "-n", dest="new_narration", help="New narration")
    p_edit.add_argument("--account", "-a", dest="new_account", help="New posting account")
    p_edit.add_argument("--position", dest="new_position", help="New posting amount")
    p_edit.add_argument("--ledger", "-l", help="Ledger name")

    p_sync = sub.add_parser("sync-monarch", help="Sync from Monarch Money")
    p_sync.add_argument("--dry-run", action="store_true", help="Preview without writing")
    p_sync.add_argument("--ledger", "-l", help="Ledger name")
    p_sync.add_argument(
        "--no-match-invoices", action="store_true",
        help="Don't mark an open invoice paid when a synced credit uniquely fits it",
    )
    p_sync.add_argument(
        "--tolerance", type=float,
        help="Dollar slack allowed between a credit and an invoice total (default exact)",
    )

    p_tax = sub.add_parser("tax", help="Estimated tax settings")
    tax_sub = p_tax.add_subparsers(dest="tax_command")
    p_tax_pattern = tax_sub.add_parser(
        "pattern", help="Read or change the accounts counted as self-employment",
    )
    tax_pattern_sub = p_tax_pattern.add_subparsers(dest="tax_pattern_action")
    tax_pattern_sub.add_parser("list", help="Show both pattern lists")
    p_tax_accounts = tax_sub.add_parser(
        "accounts",
        help="The tax ledger's accounts each pattern counts, and those none counts",
    )
    p_tax_accounts.add_argument("--year", type=int, help="Tax year (default: the configured one)")
    for action, action_help in (("add", "Add a pattern"), ("remove", "Remove a pattern")):
        p_tax_action = tax_pattern_sub.add_parser(action, help=action_help)
        p_tax_action.add_argument("--kind", choices=("se_income", "se_expense"), required=True)
        p_tax_action.add_argument(
            "--pattern", required=True,
            help="Regular expression anchored at the start of the account name",
        )

    p_mcm = sub.add_parser(
        "monarch-category-map",
        help="Read or set the Monarch category to beancount account mapping",
    )
    mcm_sub = p_mcm.add_subparsers(dest="category_map_action")

    p_mcm_list = mcm_sub.add_parser("list", help="Show the mapping")
    _add_map_scope(p_mcm_list)

    p_mcm_set = mcm_sub.add_parser("set", help="Map one category to an account")
    _add_map_scope(p_mcm_set)
    p_mcm_set.add_argument("--category", required=True,
                           help="Monarch category name, exactly as Monarch spells it")
    p_mcm_set.add_argument("--account", required=True,
                           help="Beancount account, e.g. Expenses:Internet-Services")

    p_tr = sub.add_parser(
        "transaction-rules",
        help="Read, write and test the rules that classify imported transactions",
    )
    tr_sub = p_tr.add_subparsers(dest="transaction_rules_action")

    p_tr_list = tr_sub.add_parser("list", help="Rules in evaluation order")
    p_tr_list.add_argument("--source", help="Only this source, e.g. monarch-api; '' is any-source")
    p_tr_list.add_argument("--origin", choices=("user", "migrated", "seed"))
    p_tr_list.add_argument("--search", help="Match names, condition values and action targets")
    p_tr_list.add_argument(
        "--enabled-only", action="store_true",
        help="Drop the switched-off rules an import already ignores",
    )

    p_tr_set = tr_sub.add_parser(
        "set",
        help="Create a rule, or change one by --id: --when replaces every condition, "
             "--then every action",
    )
    p_tr_set.add_argument("--id", type=int, dest="rule_id",
                          help="Change this stored rule instead of creating one")
    p_tr_set.add_argument("--source",
                          help="Importer name, e.g. monarch-api; '' is any source")
    rule_clauses.add_clause_arguments(p_tr_set)
    tr_enabled = p_tr_set.add_mutually_exclusive_group()
    tr_enabled.add_argument("--enable", dest="enabled", action="store_true",
                            default=None, help="Switch the rule on")
    tr_enabled.add_argument("--disable", dest="enabled", action="store_false",
                            default=None, help="Store it, switched off")

    p_tr_delete = tr_sub.add_parser("delete", help="Delete one rule")
    p_tr_delete.add_argument("--id", type=int, required=True, dest="rule_id")

    p_tr_test = tr_sub.add_parser(
        "test", help="Classify and book a made-up transaction against the stored rules",
    )
    p_tr_test.add_argument("--ledger", required=True,
                           help="The ledger the run would book into")
    p_tr_test.add_argument("--source", required=True,
                           help="The importer the run would be, e.g. monarch-api")
    rule_clauses.add_test_arguments(p_tr_test)

    p_tr_preview = tr_sub.add_parser(
        "preview",
        help="How many stored rows these conditions match, with a page of them; "
             "writes nothing",
    )
    p_tr_preview.add_argument("--source", required=True,
                              help="Importer name, e.g. monarch-api; '' is any source")
    rule_clauses.add_preview_arguments(p_tr_preview)

    p_tr_apply = tr_sub.add_parser(
        "apply",
        help="Apply one rule's own actions to the imported rows it matches: "
             "a dry run without --confirm",
    )
    p_tr_apply.add_argument("--id", type=int, required=True, dest="rule_id")
    p_tr_apply.add_argument(
        "--confirm", metavar="TOKEN",
        help="Apply, with the token the dry run returned; only after the user has seen "
             "every change",
    )
    p_tr_apply.add_argument(
        "--include-user", action="store_true",
        help="Also add the rule's tags to rows the user classified (nothing else changes)",
    )
    p_tr_apply.add_argument(
        "--limit", type=int, default=100,
        help="Changes per page of the dry run, 1..500 (default 100)",
    )
    p_tr_apply.add_argument(
        "--offset", type=int, default=0,
        help="The first change to list; page until it reaches `changed`",
    )

    from istota.money.db import COVERAGE_FIELDS

    p_tr_cov = tr_sub.add_parser(
        "coverage",
        help="The source values recent imports carried, what each posted to, "
             "and how many rows carried none",
    )
    p_tr_cov.add_argument("--field", choices=COVERAGE_FIELDS, default="category")
    p_tr_cov.add_argument("--limit", type=int, default=500, help="Most values returned")
    p_tr_cov.add_argument("--profile",
                          help="One Monarch profile's rows; '' the profile-less ones")

    from istota.money.core.categories import KINDS, TAG_COLORS

    p_cat = sub.add_parser(
        "categories", help="Read and change the categories rules classify into",
    )
    cat_sub = p_cat.add_subparsers(dest="categories_action")
    p_cat_list = cat_sub.add_parser("list", help="Every category with its label and account")
    p_cat_list.add_argument("--active-only", action="store_true",
                            help="Leave out archived ones")

    def ledger_account_flag(p):
        p.add_argument("--ledger-account", action="append", default=[],
                       metavar="LEDGER=ACCOUNT",
                       help="The account this category books to in one ledger, repeatable")

    p_cat_add = cat_sub.add_parser("add", help="Create a category")
    p_cat_add.add_argument("--name", required=True)
    p_cat_add.add_argument("--group", default="", help="The group above it; empty for none")
    p_cat_add.add_argument("--kind", required=True, choices=KINDS)
    p_cat_add.add_argument(
        "--account",
        help="Default account; omitted, Expenses:GROUP:NAME or Income:GROUP:NAME "
             "is suggested (a transfer needs one)",
    )
    p_cat_add.add_argument("--note")
    ledger_account_flag(p_cat_add)

    p_cat_up = cat_sub.add_parser("update", help="Change a category; unnamed fields are kept")
    p_cat_up.add_argument("--id", type=int, required=True, dest="category_id")
    p_cat_up.add_argument("--name")
    p_cat_up.add_argument("--group")
    p_cat_up.add_argument("--kind", choices=KINDS)
    p_cat_up.add_argument("--account", help="New bookings only; booked entries are not moved")
    p_cat_up.add_argument("--note")
    ledger_account_flag(p_cat_up)
    p_cat_up.add_argument("--clear-ledger-account", action="append", default=[],
                          metavar="LEDGER", help="Drop one ledger's account, repeatable")

    p_cat_ar = cat_sub.add_parser("archive", help="Hide a category from pickers; rules keep it")
    p_cat_ar.add_argument("--id", type=int, required=True, dest="category_id")
    p_cat_ar.add_argument("--undo", action="store_true", help="Unarchive it")

    p_cat_rm = cat_sub.add_parser("delete", help="Delete a category no rule uses")
    p_cat_rm.add_argument("--id", type=int, required=True, dest="category_id")

    p_cat_imp = cat_sub.add_parser(
        "import-accounts", help="One category per account open in a ledger",
    )
    p_cat_imp.add_argument("--ledger", required=True)
    p_cat_imp.add_argument("--account", action="append", required=True, dest="accounts",
                           help="An account open in that ledger, repeatable")

    p_tag = sub.add_parser("tags", help="Read and change the tags rules write onto entries")
    tag_sub = p_tag.add_subparsers(dest="tags_action")
    p_tag_list = tag_sub.add_parser("list", help="Every tag")
    p_tag_list.add_argument("--active-only", action="store_true",
                            help="Leave out archived ones")
    p_tag_add = tag_sub.add_parser("add", help="Create a tag")
    p_tag_add.add_argument("--name", required=True, help="Stored lowercased")
    p_tag_add.add_argument("--color", choices=TAG_COLORS)
    p_tag_add.add_argument("--description",
                           help="What the tag means; the classifier reads it as guidance")
    p_tag_up = tag_sub.add_parser("update", help="Change a tag; unnamed fields are kept")
    p_tag_up.add_argument("--name", required=True, help="The tag to change")
    p_tag_up.add_argument(
        "--rename",
        help="A new name; the rules, routes and booked entries that carry the tag follow it",
    )
    p_tag_up.add_argument("--color", choices=TAG_COLORS)
    p_tag_up.add_argument("--description")
    p_tag_ar = tag_sub.add_parser("archive", help="Hide a tag from pickers; rules keep it")
    p_tag_ar.add_argument("--name", required=True)
    p_tag_ar.add_argument("--undo", action="store_true", help="Unarchive it")
    p_tag_rm = tag_sub.add_parser("delete", help="Delete a tag no rule adds")
    p_tag_rm.add_argument("--name", required=True)

    p_mp = sub.add_parser(
        "monarch-profiles", help="Read and change the Monarch sync profiles",
    )
    mp_sub = p_mp.add_subparsers(dest="monarch_profiles_action")
    mp_sub.add_parser("list", help="Every profile with its ledger and include tags")
    for action, action_help in (
        ("add", "Create a profile; --ledger is required"),
        ("update", "Change a profile; unnamed fields are kept"),
    ):
        p_mp_write = mp_sub.add_parser(action, help=action_help)
        p_mp_write.add_argument("--name", required=True)
        p_mp_write.add_argument("--ledger", help="The ledger this profile syncs into")
        p_mp_write.add_argument("--lookback-days", type=int)
        p_mp_write.add_argument("--default-account",
                                help="The contra account when no rule books one")
        p_mp_write.add_argument("--recategorize-account")
        p_mp_write.add_argument(
            "--include-tag", action="append", default=[], metavar="TAG",
            help="Sync only rows carrying one of these Monarch tags, repeatable",
        )
        if action == "update":
            p_mp_write.add_argument("--drop-include-tag", action="append", default=[],
                                    metavar="TAG", help="Remove an include tag, repeatable")
    p_mp_rm = mp_sub.add_parser("remove", help="Delete a profile")
    p_mp_rm.add_argument("--name", required=True)

    sub.add_parser(
        "debug-monarch",
        help="Health-check Monarch credentials (whoami probe).",
    )

    p_csv = sub.add_parser("import-csv", help="Import transactions from CSV")
    host_path(p_csv, "file", mode=READ, help="CSV file path")
    p_csv.add_argument("--account", "-a", required=True, help="Bank account")
    p_csv.add_argument("--tag", "-t", action="append", help="Include tag")
    p_csv.add_argument("--exclude-tag", "-x", action="append", help="Exclude tag")
    p_csv.add_argument("--ledger", "-l", help="Ledger name")

    p_if = sub.add_parser(
        "import-file",
        help="Import a standard CSV, a Fidelity Full View export, an OFX or QFX statement, or "
             "a CSV or XLSX file whose layout is saved: previews without --yes, imports with it",
    )
    host_path(p_if, "file", mode=READ, help="The exported statement file")
    p_if.add_argument("--source", help="Importer name (detected from the header when absent)")
    host_path(
        p_if, "--account", mode=NOT_A_PATH,
        note="an import account name matched against stored account names; nothing opens it",
        help="The account a converted statement (OFX, saved layout) is for, as its import "
             "account names it; needed when the file names none",
    )
    p_if.add_argument(
        "--map", action="append", metavar="ACCOUNT=Assets:...",
        help="Map an unmapped account to its account in the ledger that takes "
             "everything (repeatable)",
    )
    p_if.add_argument("--yes", action="store_true",
                      help="Import; only after the user has seen the preview")
    p_if.add_argument("--limit", type=int, default=IMPORT_PREVIEW_ROWS,
                      help=f"Preview rows per page, at most 500 (default {IMPORT_PREVIEW_ROWS})")
    p_if.add_argument("--offset", type=int, default=0,
                      help="Preview rows to skip, to page past the first")

    from istota.money.core.intake import DUPLICATE_DECISIONS, REVIEW_FLAGS

    p_review = sub.add_parser("review", help="Imported transactions waiting for review")
    review_sub = p_review.add_subparsers(dest="review_action")
    p_review_list = review_sub.add_parser("list", help="Imported rows, newest first")
    p_review_list.add_argument("--flag", choices=("any", *REVIEW_FLAGS), default="any",
                               help="One review flag, or any (the default)")
    p_review_list.add_argument("--batch", type=int, help="Only this import batch")
    p_review_list.add_argument("--ledger",
                               help="Only rows booked, held or left out in this ledger")
    p_review_list.add_argument("--limit", type=int, default=50, help="At most 500")
    p_review_list.add_argument("--offset", type=int, default=0)
    review_sub.add_parser("summary", help="How many rows carry each review flag")
    p_review_show = review_sub.add_parser("show", help="One imported row with its bookings")
    p_review_show.add_argument("id", type=int)

    ids_help = "Imported transaction ids (review list); several for a bulk action"
    p_review_accept = review_sub.add_parser(
        "accept",
        help="Confirm rows as classified: clears their flags and books a hold the "
             "classifier caused",
    )
    p_review_accept.add_argument("ids", nargs="+", type=int, help=ids_help)
    p_review_book = review_sub.add_parser(
        "book-into", help="Book held or left-out rows into one ledger",
    )
    p_review_book.add_argument("ids", nargs="+", type=int, help=ids_help)
    p_review_book.add_argument("--ledger", required=True)
    p_review_leave = review_sub.add_parser(
        "leave-out", help="Keep rows out of one ledger for good",
    )
    p_review_leave.add_argument("ids", nargs="+", type=int, help=ids_help)
    p_review_leave.add_argument("--ledger", required=True)
    p_review_dup = review_sub.add_parser(
        "duplicate", help="Decide on a possible duplicate",
    )
    p_review_dup.add_argument("id", type=int)
    p_review_dup.add_argument(
        "--decision", required=True, choices=DUPLICATE_DECISIONS,
        help="book it, discard it, or replace (use the new one, for a row Monarch re-created)",
    )
    p_review_reset = review_sub.add_parser(
        "reset",
        help="--to ledger rewrites an entry edited or deleted by hand; "
             "--to rules drops the user's classification",
    )
    p_review_reset.add_argument("id", type=int)
    p_review_reset.add_argument("--to", required=True, choices=("ledger", "rules"))
    review_sub.add_parser(
        "classify-again",
        help="Send failed and uncategorized rows to the classifier again",
    )

    from istota.money.core.intake import INTAKE_SOURCES

    p_ia = sub.add_parser(
        "import-accounts",
        help="Map the accounts an import names (a Monarch account, a statement's "
             "account) onto ledger accounts",
    )
    ia_sub = p_ia.add_subparsers(dest="import_accounts_action")
    p_ia_list = ia_sub.add_parser("list", help="Every import account")
    p_ia_list.add_argument("--source", choices=INTAKE_SOURCES, help="Only this importer")
    for action, action_help in (
        ("add", "Create an import account and book the rows waiting on it"),
        ("update", "Change an import account; unnamed fields are kept"),
    ):
        p_ia_write = ia_sub.add_parser(action, help=action_help)
        if action == "add":
            p_ia_write.add_argument(
                "--from-row", type=int,
                help="A stored row's id (review list); its source and account fill "
                     "--source and --source-account, its Monarch name --label",
            )
            p_ia_write.add_argument("--source", choices=INTAKE_SOURCES)
        else:
            p_ia_write.add_argument("--id", type=int, required=True, dest="account_id")
        p_ia_write.add_argument(
            "--source-account",
            help="The account exactly as the import names it (a Monarch account's id)",
        )
        p_ia_write.add_argument("--label")
        p_ia_write.add_argument(
            "--ledger-account", action="append", default=[], metavar="LEDGER=ACCOUNT",
            help="The account this one books against in one ledger, repeatable",
        )
        if action == "update":
            p_ia_write.add_argument("--clear-ledger-account", action="append", default=[],
                                    metavar="LEDGER", help="Drop one ledger's account")
        p_ia_write.add_argument("--starts-on", help="YYYY-MM-DD; rows before it are not imported")
        p_ia_write.add_argument("--ends-on",
                                help="YYYY-MM-DD; rows on or after it are not imported")
        p_ia_write.add_argument(
            "--replaces", type=int, metavar="ID",
            help="The import account this one takes over from --starts-on; "
                 "its --ends-on is set to the same date",
        )
        p_ia_write.add_argument("--monarch-account",
                                help="The Monarch account this replaces from --starts-on")
        p_ia_write.add_argument(
            "--currency", metavar="CODE",
            help="A standard CSV account's one currency (ISO 4217, e.g. PLN): every row "
                 "must be in it, and a row naming none takes it; '' takes each row's own",
        )
        tags = p_ia_write.add_mutually_exclusive_group()
        tags.add_argument("--tag", dest="tags", action="append", metavar="NAME",
                          help="Tag every row of this account, with a rule (repeatable); "
                               "on update the list replaces the account's tags")
        tags.add_argument("--no-tags", dest="tags", action="store_const", const=[],
                          help="Remove the tags this account's rule adds")
        enabled = p_ia_write.add_mutually_exclusive_group()
        enabled.add_argument("--enabled", dest="enabled", action="store_true", default=None)
        enabled.add_argument("--disabled", dest="enabled", action="store_false",
                             help="Don't import this account")

    p_batch = sub.add_parser(
        "import-batch", help="Imports, Monarch syncs and backfills already committed",
    )
    batch_sub = p_batch.add_subparsers(dest="import_batch_action")
    p_batch_list = batch_sub.add_parser("list", help="Recent batches, newest first")
    p_batch_list.add_argument("--limit", type=int, default=20, help="At most 100")
    p_batch_show = batch_sub.add_parser("show", help="One batch's state and counts")
    p_batch_show.add_argument("batch_id", type=int)
    p_batch_show.add_argument("--rows", action="store_true",
                              help="Also list the batch's rows and where each was booked")
    p_batch_show.add_argument("--limit", type=int, default=50, help="Rows per page, at most 500")
    p_batch_show.add_argument("--offset", type=int, default=0)
    p_batch_retry = batch_sub.add_parser(
        "retry", help="Book a batch's rows again after a ledger refused them",
    )
    p_batch_retry.add_argument("batch_id", type=int)
    p_batch_undo = batch_sub.add_parser(
        "undo", help="Take a file import back out: shows the batch without --yes",
    )
    p_batch_undo.add_argument("batch_id", type=int)
    p_batch_undo.add_argument("--yes", action="store_true",
                              help="Undo; only after the user has seen the batch")

    p_classify = sub.add_parser(
        "classify", help="Classify an imported transaction; every ledger is updated to match",
    )
    p_classify.add_argument("id", type=int, help="The imported transaction's id (review list)")
    p_classify.add_argument("--category", help="Category id or label; none clears it")
    p_classify.add_argument("--tags", help="Comma-separated tag names; '' clears them")
    p_classify.add_argument("--payee", help="Payee written on the entry; '' clears it")
    p_classify.add_argument("--notes", help="Narration written on the entry; '' clears it")
    classify_skip = p_classify.add_mutually_exclusive_group()
    classify_skip.add_argument("--skip", dest="skip", action="store_true", default=None,
                               help="Book it nowhere")
    classify_skip.add_argument("--no-skip", dest="skip", action="store_false")
    p_classify.add_argument("--skip-ledger", action="append", metavar="LEDGER",
                            help="Don't book it in this ledger (repeatable; replaces the list)")
    classify_split = p_classify.add_mutually_exclusive_group()
    classify_split.add_argument(
        "--split", action="append", metavar="PART",
        help="A part of a split, SHARE(;KEY=VALUE)*: 50%%;tags=business, "
             "40.00;category=Food › Groceries, rest. Repeatable, two or more with "
             "exactly one rest; replaces the row's split",
    )
    classify_split.add_argument("--no-split", action="store_true",
                                help="Book the whole amount again, without a split")
    p_classify.add_argument("--dry-run", action="store_true",
                            help="Show the entry each ledger would get; writes nothing")

    p_run = sub.add_parser("run-scheduled", help="Run periodic money tasks (monarch sync + invoice scheduler)")
    p_run.add_argument("--dry-run", action="store_true", help="Preview without generating files")
    p_run.add_argument("--skip-monarch", action="store_true", help="Skip the monarch sync step")
    p_run.add_argument("--skip-fx", action="store_true", help="Skip the exchange-rate sync step")

    p_fx = sub.add_parser("fx", help="Exchange rates (NBP, ECB)")
    fx_sub = p_fx.add_subparsers(dest="fx_action")
    p_fx_sync = fx_sub.add_parser(
        "sync", help="Fetch the rates the ledgers need and write fx-prices.beancount",
    )
    p_fx_sync.add_argument("--backfill-days", type=int,
                           help="Days back a currency with no stored rate starts from (default 10)")
    p_fx_show = fx_sub.add_parser("show", help="Show stored rates; fetches nothing")
    p_fx_show.add_argument("--source", choices=["NBP", "ECB"], default="NBP")
    p_fx_show.add_argument("--currency", help="The foreign currency, e.g. USD")
    p_fx_show.add_argument("--date", metavar="YYYY-MM-DD",
                           help="The rate on or before this date, and the one before it")

    p_register = sub.add_parser(
        "revenue-register", help="Ryczałt revenue register of a Polish entity",
    )
    p_register.add_argument("--entity", "-e", required=True, help="Entity key (jurisdiction PL)")
    p_register.add_argument("--year", "-y", type=int, help="Tax year (default: this year)")
    p_register.add_argument("--format", choices=["json", "csv"], default="json",
                            help="csv answers the register in JPK_EWP's column order")
    p_run.add_argument(
        "--no-match-invoices", action="store_true",
        help="Don't mark an open invoice paid when a synced credit uniquely fits it",
    )
    p_run.add_argument(
        "--tolerance", type=float,
        help="Dollar slack allowed between a credit and an invoice total (default exact)",
    )

    # --- Invoice commands (nested subparser) ---
    p_inv = sub.add_parser("invoice", help="Invoice management")
    inv_sub = p_inv.add_subparsers(dest="invoice_command")

    p_inv_gen = inv_sub.add_parser("generate", help="Generate invoices")
    p_inv_gen.add_argument("--period", "-p", metavar="YYYY-MM",
                           help="Bill unbilled work dated on or before the end of this "
                                "month (earlier months included)")
    p_inv_gen.add_argument("--client", "-c", help="Filter by client")
    p_inv_gen.add_argument("--entity", "-e", help="Filter by entity")
    p_inv_gen.add_argument("--entry", action="append", metavar="UID",
                           help="Bill exactly this entry (repeatable); --period is ignored")
    p_inv_gen.add_argument("--dry-run", action="store_true", help="Preview only")

    p_inv_list = inv_sub.add_parser("list", help="List invoices")
    p_inv_list.add_argument("--client", "-c", help="Filter by client")
    p_inv_list.add_argument("--all", "-a", dest="show_all", action="store_true", help="Include paid")
    p_inv_list.add_argument("--active", action="store_true", help="Leave voided invoices out")

    p_review = inv_sub.add_parser("review", help="Review synced invoice payments")
    review_sub = p_review.add_subparsers(dest="invoice_review_command")
    p_review_list = review_sub.add_parser("list", help="List payment reviews")
    p_review_list.add_argument("--all", dest="show_all", action="store_true")
    p_review_settle = review_sub.add_parser("settle", help="Settle a candidate invoice")
    p_review_settle.add_argument("ledger_txn_id")
    p_review_settle.add_argument("--invoice", dest="invoice_number", required=True)
    p_review_dismiss = review_sub.add_parser("dismiss", help="Dismiss a payment review")
    p_review_dismiss.add_argument("ledger_txn_id")
    p_match = inv_sub.add_parser(
        "match", help="List credits that could pay an invoice, or link one to it",
    )
    p_match.add_argument("invoice_number")
    p_match.add_argument("ledger_txn_id", nargs="?")
    p_match.add_argument("--tolerance", type=float, default=0.0)
    p_matches = inv_sub.add_parser("matches", help="Show settled and reverted payments")
    p_matches.add_argument("--invoice", dest="invoice_number")

    p_inv_paid = inv_sub.add_parser("paid", help="Record payment")
    p_inv_paid.add_argument("invoice_number", help="Invoice number")
    p_inv_paid.add_argument("--date", "-d", dest="payment_date", required=True, help="Payment date")
    p_inv_paid.add_argument("--bank", "-b", help="Bank account")
    p_inv_paid.add_argument("--no-post", action="store_true", help="Skip ledger posting")
    p_inv_paid.add_argument("--ledger", "-l", help="Ledger name")

    p_inv_create = inv_sub.add_parser("create", help="Create manual invoice")
    p_inv_create.add_argument("client_key", help="Client key")
    p_inv_create.add_argument("--service", "-s", help="Service key")
    p_inv_create.add_argument("--qty", "-q", type=float, help="Quantity")
    p_inv_create.add_argument("--description", help="Description")
    p_inv_create.add_argument("--entity", "-e", help="Entity key")
    p_inv_create.add_argument(
        "--item", action="append",
        help="Manual item: \"description\" amount [unit=U] [pkwiu=CODE] [ryczalt_rate=RATE]",
    )

    p_inv_unpaid = inv_sub.add_parser(
        "unpaid", help="Reopen a paid invoice (inverse of `invoice paid`)",
    )
    p_inv_unpaid.add_argument("invoice_number", help="Invoice number")

    p_inv_void = inv_sub.add_parser("void", help="Void an invoice")
    p_inv_void.add_argument("invoice_number", help="Invoice number")
    p_inv_void.add_argument("--reason", help="Why the invoice was voided")
    p_inv_void.add_argument("--replaced-by", dest="replaced_by", metavar="N,N",
                            help="Invoices that replace this one, comma-separated")
    p_inv_void.add_argument("--force", action="store_true", help="Void even if paid")
    p_inv_void.add_argument("--delete-pdf", action="store_true",
                            help="Delete the PDF instead of renaming it -VOID")

    p_inv_rv = inv_sub.add_parser(
        "record-void", help="Record a past voided number that has no record",
    )
    p_inv_rv.add_argument("invoice_number", help="Invoice number")
    p_inv_rv.add_argument("--client", required=True, help="Client key")
    p_inv_rv.add_argument("--date", required=True, help="Issue date (YYYY-MM-DD)")
    p_inv_rv.add_argument("--total", required=True, type=float, help="Invoice total")
    p_inv_rv.add_argument("--voided-on", dest="voided_on", required=True,
                          help="Date it was voided (YYYY-MM-DD)")
    p_inv_rv.add_argument("--entity", "-e", help="Entity key (default: the client's)")
    p_inv_rv.add_argument("--reason", help="Why the invoice was voided")
    p_inv_rv.add_argument("--replaced-by", dest="replaced_by", metavar="N,N",
                          help="Invoices that replace this one, comma-separated")
    p_inv_rv.add_argument("--was-paid", action="store_true",
                          help="It had been paid before it was voided")

    # --- Work commands (nested subparser) ---
    p_work = sub.add_parser("work", help="Work log management")
    work_sub = p_work.add_subparsers(dest="work_command")

    p_wl = work_sub.add_parser("list", help="List work entries")
    p_wl.add_argument("--client", "-c", help="Filter by client")
    p_wl.add_argument("--period", "-p", help="Filter by period (YYYY-MM)")
    p_wl.add_argument("--uninvoiced", action="store_true", help="Uninvoiced only")
    p_wl.add_argument("--invoiced", action="store_true", help="Invoiced only")

    p_wa = work_sub.add_parser("add", help="Add work entry")
    p_wa.add_argument("--date", "-d", dest="entry_date", required=True, help="Date (YYYY-MM-DD)")
    p_wa.add_argument("--client", "-c", required=True, help="Client key")
    p_wa.add_argument("--service", "-s", required=True, help="Service key")
    p_wa.add_argument("--qty", "-q", type=float, help="Quantity")
    p_wa.add_argument("--amount", type=float, help="Fixed amount")
    p_wa.add_argument("--discount", type=float, help="Discount")
    p_wa.add_argument("--description", help="Description")
    p_wa.add_argument("--entity", "-e", help="Entity override")
    p_wa.add_argument("--separate", action=argparse.BooleanOptionalAction, default=None,
                      help="Always invoice this entry on its own")

    p_wu = work_sub.add_parser("update", help="Update work entry")
    p_wu.add_argument("entry_id", type=int, help="Entry ID")
    p_wu.add_argument("--date", "-d", dest="entry_date", help="Date (YYYY-MM-DD)")
    p_wu.add_argument("--client", "-c", help="Client key")
    p_wu.add_argument("--service", "-s", help="Service key")
    p_wu.add_argument("--qty", "-q", type=float, help="Quantity")
    p_wu.add_argument("--amount", type=float, help="Fixed amount")
    p_wu.add_argument("--discount", type=float, help="Discount")
    p_wu.add_argument("--description", help="Description")
    p_wu.add_argument("--entity", "-e", help="Entity override")
    p_wu.add_argument("--separate", action=argparse.BooleanOptionalAction, default=None,
                      help="Always invoice this entry on its own")

    p_wr = work_sub.add_parser("remove", help="Remove work entry")
    p_wr.add_argument("entry_id", type=int, help="Entry ID")

    p_we = work_sub.add_parser(
        "export", help="Export work entries and invoices (prints to stdout if no --out)",
    )
    p_we.add_argument("--format", choices=["csv", "json"], default="csv",
                      help="csv for a spreadsheet, json for a complete copy")
    p_we.add_argument("--year", type=int, help="Only entries dated in this year")
    host_path(p_we, "--out", "-o", mode=WRITE, default=None,
              help="Workspace path to write the export to")

    # --- Portfolio commands (nested subparser) ---
    p_pf = sub.add_parser("portfolio", help="Portfolio positions snapshots")
    pf_sub = p_pf.add_subparsers(dest="portfolio_command")

    p_pf_imp = pf_sub.add_parser("import", help="Import a positions CSV")
    host_path(p_pf_imp, "file", mode=READ, help="CSV file path")
    p_pf_imp.add_argument("--source", "-s", help="Import source name (auto-detected)")
    p_pf_imp.add_argument("--dry-run", action="store_true", help="Preview without writing")
    p_pf_imp.add_argument("--replace", type=int, help="Delete this snapshot id first")

    pf_sub.add_parser("snapshots", help="List imported snapshots")

    p_pf_sum = pf_sub.add_parser("summary", help="Current-state portfolio summary")
    p_pf_sum.add_argument("--snapshot", type=int, help="Snapshot id (default latest)")
    p_pf_sum.add_argument("--group", "-g", help="Filter by account group")

    p_pf_hist = pf_sub.add_parser("history", help="Value over time")
    p_pf_hist.add_argument(
        "--group-by", dest="group_by",
        choices=["total", "group", "account_type", "asset_class"],
        help="Stack the series by this dimension",
    )
    p_pf_hist.add_argument("--group", "-g", help="Filter by account group")

    p_pf_diff = pf_sub.add_parser("diff", help="Diff two snapshots")
    p_pf_diff.add_argument("older", type=int, help="Older snapshot id")
    p_pf_diff.add_argument("newer", type=int, help="Newer snapshot id")

    p_pf_sym = pf_sub.add_parser("symbol", help="One symbol's history")
    p_pf_sym.add_argument("symbol", help="Ticker symbol")

    p_pf_del = pf_sub.add_parser("delete-snapshot", help="Hard-delete a snapshot")
    p_pf_del.add_argument("snapshot_id", type=int, help="Snapshot id")
    p_pf_del.add_argument("--confirmed", action="store_true",
                          help="Required: this is irreversible")

    p_pf_acc = pf_sub.add_parser("accounts", help="Account registry (list/update)")
    p_pf_acc.add_argument("--set-group", nargs=2, metavar=("ID", "GROUP"),
                          help="Set an account's group label (an owner, a purpose — any grouping)")
    p_pf_acc.add_argument("--set-type", nargs=2, metavar=("ID", "TYPE"),
                          help="Set an account's type")
    p_pf_acc.add_argument("--exclude", type=int, help="Exclude account from summaries")
    p_pf_acc.add_argument("--include", type=int, help="Re-include account")

    pf_sub.add_parser("classifications", help="List symbol classifications")

    p_pf_cls = pf_sub.add_parser("classify", help="Set a symbol classification")
    p_pf_cls.add_argument("symbol", help="Ticker symbol")
    p_pf_cls.add_argument("--asset-class", dest="asset_class", required=True)
    p_pf_cls.add_argument("--sub-class", dest="sub_class", help="Sub asset class")
    p_pf_cls.add_argument("--geography", help="Geography label")

    p_pf_uncls = pf_sub.add_parser("unclassify", help="Remove a symbol classification")
    p_pf_uncls.add_argument("symbol", help="Ticker symbol")

    pf_sub.add_parser(
        "autoclass",
        help="Auto-classify unclassified symbols (ticker lookup + heuristics)",
    )

    return parser


def commands() -> dict:
    """Every verb, flattened, keyed the way the argv reads: a group's
    sub-command is ``"<group> <action>"``.

    A function rather than a module-level constant, and that is not a style
    choice. The other skill CLIs build their table as a dict literal inside
    ``main``, so each handler name is resolved against module globals when
    ``main`` runs — which is what lets a test replace one with
    ``monkeypatch.setattr(module, "cmd_x", recorder)`` and have dispatch see
    it. A constant built at import freezes the original function objects and
    the patch is silently ignored: the host-path refusal tests drive every
    stamped argument that way, and four of them ran the real command instead.
    Evaluating the body per call restores that while still being something
    ``tests/test_skill_money.py`` can ask for whole and compare against the
    parser, which a table living inside ``main`` cannot be.
    """
    return {
        "list": cmd_list,
        "check": cmd_check,
        "balances": cmd_balances,
        "query": cmd_query,
        "report": cmd_report,
        "lots": cmd_lots,
        "wash-sales": cmd_wash_sales,
        "backfill-ids": cmd_backfill_ids,
        "rename-account": cmd_rename_account,
        "add-transaction": cmd_add_transaction,
        "edit-transaction": cmd_edit_transaction,
        "sync-monarch": cmd_sync_monarch,
        "debug-monarch": cmd_debug_monarch,
        "import-csv": cmd_import_csv,
        "import-file": cmd_import_file,
        "review list": cmd_review_list,
        "review summary": cmd_review_summary,
        "review show": cmd_review_show,
        "review accept": cmd_review_accept,
        "review book-into": cmd_review_book_into,
        "review leave-out": cmd_review_leave_out,
        "review duplicate": cmd_review_duplicate,
        "review reset": cmd_review_reset,
        "review classify-again": cmd_review_classify_again,
        "import-accounts list": cmd_import_accounts_list,
        "import-accounts add": cmd_import_accounts_add,
        "import-accounts update": cmd_import_accounts_update,
        "import-batch list": cmd_import_batch_list,
        "import-batch show": cmd_import_batch_show,
        "import-batch retry": cmd_import_batch_retry,
        "import-batch undo": cmd_import_batch_undo,
        "classify": cmd_classify,
        "run-scheduled": cmd_run_scheduled,
        "fx sync": cmd_fx_sync,
        "fx show": cmd_fx_show,
        "revenue-register": cmd_revenue_register,
        "transaction-rules list": cmd_transaction_rules_list,
        "transaction-rules set": cmd_transaction_rules_set,
        "transaction-rules test": cmd_transaction_rules_test,
        "transaction-rules delete": cmd_transaction_rules_delete,
        "transaction-rules preview": cmd_transaction_rules_preview,
        "transaction-rules coverage": cmd_transaction_rules_coverage,
        "transaction-rules apply": cmd_transaction_rules_apply,
        "categories list": cmd_categories_list,
        "categories add": cmd_categories_add,
        "categories update": cmd_categories_update,
        "categories archive": cmd_categories_archive,
        "categories delete": cmd_categories_delete,
        "categories import-accounts": cmd_categories_import_accounts,
        "tags list": cmd_tags_list,
        "tags add": cmd_tags_add,
        "tags update": cmd_tags_update,
        "tags archive": cmd_tags_archive,
        "tags delete": cmd_tags_delete,
        "monarch-profiles list": cmd_monarch_profiles_list,
        "monarch-profiles add": cmd_monarch_profiles_add,
        "monarch-profiles update": cmd_monarch_profiles_update,
        "monarch-profiles remove": cmd_monarch_profiles_remove,
        "monarch-category-map list": cmd_monarch_category_map_list,
        "monarch-category-map set": cmd_monarch_category_map_set,
        "invoice generate": cmd_invoice_generate,
        "invoice list": cmd_invoice_list,
        "invoice review list": cmd_invoice_review_list,
        "invoice review settle": cmd_invoice_review_settle,
        "invoice review dismiss": cmd_invoice_review_dismiss,
        "invoice match": cmd_invoice_match,
        "invoice matches": cmd_invoice_matches,
        "invoice paid": cmd_invoice_paid,
        "invoice create": cmd_invoice_create,
        "invoice unpaid": cmd_invoice_unpaid,
        "invoice void": cmd_invoice_void,
        "invoice record-void": cmd_invoice_record_void,
        "work list": cmd_work_list,
        "work add": cmd_work_add,
        "work update": cmd_work_update,
        "work remove": cmd_work_remove,
        "work export": cmd_work_export,
        "portfolio import": cmd_portfolio_import,
        "portfolio snapshots": cmd_portfolio_snapshots,
        "portfolio summary": cmd_portfolio_summary,
        "portfolio history": cmd_portfolio_history,
        "portfolio diff": cmd_portfolio_diff,
        "portfolio symbol": cmd_portfolio_symbol,
        "portfolio delete-snapshot": cmd_portfolio_delete_snapshot,
        "portfolio accounts": cmd_portfolio_accounts,
        "portfolio classifications": cmd_portfolio_classifications,
        "portfolio classify": cmd_portfolio_classify,
        "portfolio unclassify": cmd_portfolio_unclassify,
        "portfolio autoclass": cmd_portfolio_autoclass,
        "tax accounts": cmd_tax_accounts,
        "tax pattern list": cmd_tax_pattern_list,
        "tax pattern add": cmd_tax_pattern_add,
        "tax pattern remove": cmd_tax_pattern_remove,
    }

#: Each group, and the argparse dest its own subparser stores the action in.
GROUP_ACTION_DEST = {
    "transaction-rules": "transaction_rules_action",
    "categories": "categories_action",
    "tags": "tags_action",
    "monarch-profiles": "monarch_profiles_action",
    "monarch-category-map": "category_map_action",
    "invoice": "invoice_command",
    "invoice review": "invoice_review_command",
    "work": "work_command",
    "portfolio": "portfolio_command",
    "tax": "tax_command",
    "tax pattern": "tax_pattern_action",
    "review": "review_action",
    "import-accounts": "import_accounts_action",
    "import-batch": "import_batch_action",
    "fx": "fx_action",
}


def main(argv=None):
    parser = build_parser()
    args = parse_and_resolve(parser, argv)

    command = args.command
    while command in GROUP_ACTION_DEST:
        action = getattr(args, GROUP_ACTION_DEST[command], None)
        if not action:
            # A group named with no action: argparse prints that group's help
            # and exits 0 from inside `parse_args`, which is where the model
            # reads the actions. Nothing below runs.
            parser.parse_args([*command.split(), "--help"])
        command = f"{command} {action}"

    table = commands()
    if command not in table:
        parser.print_help()
        sys.exit(1)

    # Every handler prints its own envelope through `_output` and returns
    # nothing, so the epilogue's job here is the facade's rule that a raised
    # exception comes back as one JSON line and exit 1 rather than a traceback.
    run_skill_cli(table, args, command=command, handlers_print=True)


if __name__ == "__main__":
    main()
