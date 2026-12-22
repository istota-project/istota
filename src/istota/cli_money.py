"""Operator-facing ``istota money …`` CLI.

Sibling of ``istota resource ensure`` and ``istota briefing ensure``.
Mutations print ``STATE: created|updated|noop`` and exit 0; hard errors
print ``error: …`` to stderr and exit 2. Safe for Ansible.
"""

from __future__ import annotations

import argparse
from dataclasses import replace as replace_dataclass
import json
import sys
import tomli
from pathlib import Path
from typing import Any

from istota.money import config_store, rule_clauses
from istota.money.core import categories as category_model
from istota.money.core import rules as rule_engine
from istota.money.core import vat
from istota.money.db import COVERAGE_FIELDS


def _load_user_ctx(istota_config, user_id: str):
    """Resolve the user's UserContext via the module-aware loader."""
    from istota.money._loader import UserNotFoundError, resolve_for_user

    try:
        return resolve_for_user(user_id, istota_config)
    except UserNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(2)


def _print_state(state: str, message: str) -> None:
    print(f"STATE: {state} {message}")


def _print_error(msg: str) -> int:
    print(f"error: {msg}", file=sys.stderr)
    return 2


def _print_in_use(exc) -> int:
    """An `InUseError` with the rule ids it names, when it names any: a tag a
    ledger route alone names has none."""
    if not exc.rule_ids:
        return _print_error(str(exc))
    return _print_error(f"{exc} (ids {', '.join(str(i) for i in exc.rule_ids)})")


def _blocked_by_references(scan_fn, ctx, key: str) -> int | None:
    """Refuse a delete the shared reference guard blocks, or return None.

    The same guards the web routes enforce. They live in ``config_refs``
    rather than only in the route so this claim holds on every surface — an
    agent reaching for ``istota money service remove`` must not be able to
    unbill a client's work in a way the browser refuses to.
    """

    scan = scan_fn(ctx.db_path, ctx.data_dir, key)
    if scan.scan_failed is not None:
        return _print_error(
            f"could not check what references this record: {scan.scan_failed}",
        )
    if scan.blocked_reason is not None:
        return _print_error(scan.blocked_reason)
    return None


# =============================================================================
# Top-level dispatch
# =============================================================================


def add_subparser(subparsers: "argparse._SubParsersAction") -> None:
    """Register the ``money`` subcommand group on the istota CLI."""
    p = subparsers.add_parser(
        "money", help="Money module: config management + accounting operations",
    )
    sub = p.add_subparsers(dest="money_action", required=True)

    _add_config(sub)
    _add_client(sub)
    _add_company(sub)
    _add_service(sub)
    _add_tax(sub)
    _add_monarch(sub)
    _add_rules(sub)
    _add_categories(sub)
    _add_tags(sub)
    _add_ledgers(sub)
    _add_import_file(sub)
    _add_review(sub)
    _add_import_accounts(sub)
    _add_ledger_routes(sub)
    _add_operational(sub)


def dispatch(args, istota_config) -> int:
    """Dispatch ``istota money …``. Returns the exit code."""
    action = args.money_action
    handler = _DISPATCH.get(action)
    if handler is None:
        return _print_error(f"unknown money action: {action}")
    from istota.money.intake_ops import ImportBusy

    try:
        return handler(args, istota_config)
    except (ValueError, ImportBusy) as exc:
        return _print_error(str(exc))


# =============================================================================
# Operational commands — `istota money list|invoice|work|sync-monarch|…`
#
# The accounting operations live in the money Click command-tree
# (``istota.money.cli``). Rather than reimplement them, we resolve the user the
# istota way (``resolve_for_user`` → DB) and forward to that tree in-process
# with the resolved :class:`Context` injected, exactly as the money skill does.
# Click is an internal engine; the user-facing entry follows istota patterns
# (``-u USER``, DB-backed, no env-var config, no standalone binary).
# =============================================================================

# Maps each forwarded subcommand name to its help text. Names mirror the
# top-level command/group names in ``istota.money.cli``. (The config-management
# names — config/client/company/service/tax/monarch — are handled natively
# above and deliberately excluded here.)
_OPERATIONAL_COMMANDS = {
    "list": "List transactions in a ledger",
    "check": "Validate a ledger with bean-check",
    "balances": "Show account balances",
    "query": "Run a BQL query against a ledger",
    "report": "Generate a financial report",
    "lots": "Show tax lots (experimental: money_tax)",
    "wash-sales": "Detect wash sales (experimental: money_wash_sales)",
    "backfill-ids": "Backfill stable transaction ids",
    "rename-account": "Rename an account in a ledger and every money store",
    "add-transaction": "Append a transaction to a ledger",
    "edit-transaction": "Edit a transaction in place by id",
    "import-csv": "Import transactions from a CSV file",
    "sync-monarch": "Sync transactions from Monarch Money",
    "debug-monarch": "Health-check Monarch credentials",
    "run-scheduled": "Run the periodic sync + invoice scheduler",
    "fx": "Exchange rates (sync/show)",
    "revenue-register": "Ryczałt revenue register of a Polish entity (json/table/csv)",
    "users": "List users visible to the money CLI",
    "invoice": "Invoice management (generate/list/paid/create/void)",
    "work": "Work-entry tracking (list/add/update/remove)",
    "portfolio": "Portfolio positions (import/snapshots/summary/history/diff/accounts/classify)",
}


def _add_operational(sub) -> None:
    """Register one passthrough subparser per operational command.

    ``add_help=False`` + ``REMAINDER`` hand the command's own arguments
    (including ``--help``) verbatim to the money Click tree.
    """
    for name, help_text in _OPERATIONAL_COMMANDS.items():
        op = sub.add_parser(name, help=help_text, add_help=False)
        op.add_argument(
            "rest", nargs=argparse.REMAINDER,
            help="Arguments forwarded to the money command (use -u/--user)",
        )


def _pop_user(rest: list[str]) -> tuple[str | None, list[str]]:
    """Pull a ``-u`` / ``--user`` value out of a verbatim arg list.

    Money's Click subcommands never define their own ``-u``, so any ``-u`` /
    ``--user`` in the forwarded args is the group-level user selector. Returns
    ``(user_id, remaining_args)``.
    """
    out: list[str] = []
    user: str | None = None
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok in ("-u", "--user"):
            if i + 1 < len(rest):
                user = rest[i + 1]
                i += 2
                continue
            i += 1
            continue
        if tok.startswith("--user="):
            user = tok[len("--user="):]
            i += 1
            continue
        if tok.startswith("-u") and len(tok) > 2:
            user = tok[2:]
            i += 1
            continue
        out.append(tok)
        i += 1
    return user, out


def _invoke_money_cli(istota_config, user_id: str, click_args: list[str]) -> int:
    """Forward to the money Click tree with a DB-resolved Context injected."""
    from istota.money import load_user_secrets
    from istota.money.cli import Context, cli
    from istota.skills._cli import invoke_click

    user_ctx = _load_user_ctx(istota_config, user_id)  # exits(2) on UserNotFound
    obj = Context()
    obj.framework_config = istota_config
    obj.framework_db_path = getattr(istota_config, "db_path", None)
    obj.users[user_id] = user_ctx
    obj.activate_user(user_id)
    try:
        obj.secrets = load_user_secrets(user_id, istota_config) or None
    except Exception:  # secrets are optional; never block a read-only command
        obj.secrets = None

    result = invoke_click(cli, ["-u", user_id, *click_args], obj)
    if result.stdout:
        sys.stdout.write(result.stdout)
    if result.exception is not None and not isinstance(result.exception, SystemExit):
        return _print_error(
            f"{type(result.exception).__name__}: {result.exception}"
        )
    return result.exit_code or 0


def _operational_dispatch(args, istota_config) -> int:
    return dispatch_operational(
        args.money_action, list(getattr(args, "rest", None) or []), istota_config,
    )


def is_operational(name: str) -> bool:
    """True if ``name`` is a money operational command (forwarded to Click)."""
    return name in _OPERATIONAL_COMMANDS


def dispatch_operational(name: str, raw_args: list[str], istota_config) -> int:
    """Forward an operational command + its verbatim args to the money Click tree.

    The single entry both the argparse subparser path and the ``main()`` argv
    peel funnel through (argparse ``REMAINDER`` can't capture a leading option
    such as ``-u``, so the peel handles those before ``parse_args``).
    """
    user_id, click_args = _pop_user(list(raw_args))
    if not user_id:
        return _print_error(f"money {name}: --user/-u is required")
    return _invoke_money_cli(istota_config, user_id, [name, *click_args])


# =============================================================================
# `istota money config …`
# =============================================================================


def _add_config(sub) -> None:
    cfg = sub.add_parser("config", help="Show / import / export / diff config")
    cfg_sub = cfg.add_subparsers(dest="config_action", required=True)

    show = cfg_sub.add_parser("show", help="Show current DB config")
    show.add_argument("--user", "-u", required=True)
    show.add_argument(
        "--section", choices=("invoicing", "tax", "monarch"),
        help="Show only this section",
    )
    show.add_argument(
        "--format", choices=("toml", "json"), default="toml",
    )

    imp = cfg_sub.add_parser("import", help="Import a TOML file into the DB")
    imp.add_argument("--user", "-u", required=True)
    imp.add_argument("--file", required=True)
    imp.add_argument(
        "--section", choices=("invoicing", "tax", "monarch"),
        help="Limit to one section (otherwise auto-detected)",
    )
    imp.add_argument("--dry-run", action="store_true",
                     help="Show what would change; write nothing")
    imp.add_argument("--replace", action="store_true",
                     help="Truncate in-scope collections before upserting")
    imp.add_argument("--strict", action="store_true",
                     help="Fail on unknown TOML keys")

    exp = cfg_sub.add_parser("export", help="Export DB config to TOML")
    exp.add_argument("--user", "-u", required=True)
    exp.add_argument(
        "--section", choices=("invoicing", "tax", "monarch"),
        help="Export only this section (default: combined file)",
    )
    exp.add_argument("--file", help="Write to this path instead of stdout")

    diff = cfg_sub.add_parser("diff", help="Show diff of a TOML file vs DB")
    diff.add_argument("--user", "-u", required=True)
    diff.add_argument("--file", required=True)
    diff.add_argument(
        "--section", choices=("invoicing", "tax", "monarch"),
    )


def _config_dispatch(args, istota_config) -> int:
    sub = args.config_action
    if sub == "show":
        return _config_show(args, istota_config)
    if sub == "import":
        return _config_import(args, istota_config)
    if sub == "export":
        return _config_export(args, istota_config)
    if sub == "diff":
        return _config_diff(args, istota_config)
    return _print_error(f"unknown config action: {sub}")


def _config_show(args, istota_config) -> int:
    ctx = _load_user_ctx(istota_config, args.user)
    sections = [args.section] if args.section else ["invoicing", "tax", "monarch"]
    out: dict[str, Any] = {}
    for sec in sections:
        out[sec] = _section_to_dict(ctx, sec)

    if args.format == "json":
        print(json.dumps(out, indent=2, default=str, ensure_ascii=False))
        return 0
    import tomli_w
    if args.section:
        # Single-section TOML — strip the section wrapper for tax / monarch.
        body = out[sections[0]]
        if sections[0] in ("tax", "monarch"):
            body = body.get(sections[0], body)
        print(tomli_w.dumps(_clean_for_toml(body)), end="")
    else:
        combined = {}
        if "invoicing" in out and out["invoicing"]:
            combined["invoicing"] = out["invoicing"]
        if "tax" in out and out["tax"]:
            tax = out["tax"]
            combined["tax"] = tax.get("tax", tax)
        if "monarch" in out and out["monarch"]:
            mon = out["monarch"]
            combined["monarch"] = mon.get("monarch", mon)
        print(tomli_w.dumps(_clean_for_toml(combined)), end="")
    return 0


def _section_to_dict(ctx, section: str) -> dict:
    if section == "invoicing":
        return config_store.invoicing_to_toml_dict(
            config_store.load_invoicing(ctx.db_path),
        )
    if section == "tax":
        return config_store.tax_to_toml_dict(config_store.load_tax(ctx.db_path))
    if section == "monarch":
        return config_store.monarch_to_toml_dict(
            config_store.load_monarch(ctx.db_path),
        )
    raise ValueError(f"unknown section: {section}")


def _clean_for_toml(value: Any) -> Any:
    """Recursively drop None values so tomli_w doesn't choke."""
    if isinstance(value, dict):
        return {k: _clean_for_toml(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_clean_for_toml(v) for v in value]
    return value


def _detect_section(parsed: dict) -> str | None:
    """Heuristic: which section does this TOML look like?"""
    if "tax" in parsed and isinstance(parsed["tax"], dict):
        if "monarch" in parsed or any(
            k in parsed for k in ("companies", "clients", "services")
        ):
            return None  # combined
        return "tax"
    if "monarch" in parsed and isinstance(parsed["monarch"], dict):
        return "monarch"
    if any(k in parsed for k in (
        "companies", "clients", "services", "company",
        "accounting_path", "next_invoice_number",
    )):
        return "invoicing"
    return None


def _config_import(args, istota_config) -> int:
    ctx = _load_user_ctx(istota_config, args.user)
    path = Path(args.file)
    if not path.exists():
        return _print_error(f"file not found: {path}")
    parsed = tomli.loads(path.read_text())

    section = args.section
    sections_to_import: list[str] = []
    if section:
        sections_to_import = [section]
    else:
        detected = _detect_section(parsed)
        if detected:
            sections_to_import = [detected]
        else:
            invoicing_top_keys = (
                "companies", "clients", "services", "company",
                "accounting_path", "next_invoice_number",
            )
            has_invoicing = (
                "invoicing" in parsed
                or any(k in parsed for k in invoicing_top_keys)
            )
            if has_invoicing:
                sections_to_import.append("invoicing")
            if "tax" in parsed:
                sections_to_import.append("tax")
            if "monarch" in parsed:
                sections_to_import.append("monarch")
            if not sections_to_import:
                return _print_error("no recognized sections in TOML")

    for sec in sections_to_import:
        section_data = _extract_section_data(parsed, sec)
        if section_data is None:
            print(f"section={sec}  (no data — skipped)")
            continue
        unknown = _unknown_keys(sec, section_data)
        if unknown:
            if args.strict:
                return _print_error(
                    f"unknown keys in section {sec}: {sorted(unknown)}",
                )
            for key in sorted(unknown):
                print(f"warning: unknown key in {sec}: {key}", file=sys.stderr)
        print(f"section={sec}")
        diff_lines = _compute_section_diff(ctx, sec, section_data, args.replace)
        for state, msg in diff_lines:
            _print_state(state, msg)
        if not args.dry_run:
            _apply_section_import(ctx, sec, section_data, args.replace)
    return 0


_INVOICING_TOP_KEYS = {
    "accounting_path", "invoice_output", "next_invoice_number",
    "default_entity", "currency", "default_ar_account", "default_bank_account",
    "notifications", "days_until_overdue",
    "companies", "clients", "services", "company",  # collections / legacy
}
_INVOICING_COMPANY_KEYS = {
    "name", "address", "email", "payment_instructions", "logo",
    "ar_account", "bank_account", "currency",
    "payment_detection_enabled", "payment_detection_ledger",
    "payment_detection_income_account",
    *vat.ENTITY_TAX_FIELDS,
}
_INVOICING_CLIENT_KEYS = {
    "name", "address", "email", "terms", "ar_account", "entity", "invoicing",
    *vat.CLIENT_TAX_FIELDS,
}
_INVOICING_CLIENT_INVOICING_KEYS = {
    "schedule", "day", "ledger_posting", "reminder_days", "notifications",
    "days_until_overdue", "bundles", "separate",
}
_INVOICING_SERVICE_KEYS = {
    "display_name", "rate", "type", "income_account", *vat.SERVICE_TAX_FIELDS,
}

_TAX_TOP_KEYS = {
    "filing_status", "tax_year", "state",
    "w2", "spouse", "options", "accounts", "estimated_payments", "safe_harbor",
    "rates",
}
# [tax.w2] is yours; [tax.spouse.w2] takes the same keys.
_TAX_W2_KEYS = {"income", "ss_wages", "federal_withholding", "state_withholding", "months"}
_TAX_SPOUSE_KEYS = {"w2", "se"}
_TAX_SPOUSE_SE_KEYS = {"income_ytd"}
_TAX_ESTIMATED_KEYS = {"federal", "state"}
_TAX_OPTIONS_KEYS = {"enable_qbi_deduction"}
_TAX_ACCOUNTS_KEYS = {"se_income", "se_expenses"}
_TAX_SAFE_HARBOR_KEYS = {
    "prior_year_federal_tax", "prior_year_state_tax", "prior_year_agi",
    "prior_year_state_agi",
}
_TAX_RATES_KEYS = {
    "ss_wage_base", "ss_rate", "medicare_rate", "se_taxable_fraction",
    "federal_standard_deduction", "state_standard_deduction",
    "federal_brackets", "state_brackets",
}

_MONARCH_TOP_KEYS = {"sync", "accounts", "categories", "tags", "profiles",
                     "email", "password", "session_token"}
_MONARCH_SYNC_KEYS = {"lookback_days", "default_account", "recategorize_account"}
_MONARCH_PROFILE_KEYS = {
    "ledger", "lookback_days", "default_account", "recategorize_account",
    "sync", "accounts", "categories", "tags",
}
_MONARCH_TAG_KEYS = {"include", "exclude"}


def _unknown_keys(section: str, data: dict) -> set[str]:
    """Return any unknown TOML keys in the section. Used by ``--strict``."""
    bad: set[str] = set()
    if section == "invoicing":
        for k in data:
            if k not in _INVOICING_TOP_KEYS:
                bad.add(k)
        for company in (data.get("companies") or {}).values():
            bad |= {f"companies.*.{k}" for k in company
                    if k not in _INVOICING_COMPANY_KEYS}
        for client in (data.get("clients") or {}).values():
            bad |= {f"clients.*.{k}" for k in client
                    if k not in _INVOICING_CLIENT_KEYS}
            for k in (client.get("invoicing") or {}):
                if k not in _INVOICING_CLIENT_INVOICING_KEYS:
                    bad.add(f"clients.*.invoicing.{k}")
        for svc in (data.get("services") or {}).values():
            bad |= {f"services.*.{k}" for k in svc
                    if k not in _INVOICING_SERVICE_KEYS}
    elif section == "tax":
        tax = data.get("tax", data)
        for k in tax:
            if k not in _TAX_TOP_KEYS:
                bad.add(f"tax.{k}")
        for k in _toml_table(tax.get("w2")):
            if k not in _TAX_W2_KEYS:
                bad.add(f"tax.w2.{k}")
        spouse = _toml_table(tax.get("spouse"))
        for k in spouse:
            if k not in _TAX_SPOUSE_KEYS:
                bad.add(f"tax.spouse.{k}")
        for k in _toml_table(spouse.get("w2")):
            if k not in _TAX_W2_KEYS:
                bad.add(f"tax.spouse.w2.{k}")
        for k in _toml_table(spouse.get("se")):
            if k not in _TAX_SPOUSE_SE_KEYS:
                bad.add(f"tax.spouse.se.{k}")
        for k in tax.get("estimated_payments", {}) or {}:
            if k not in _TAX_ESTIMATED_KEYS:
                bad.add(f"tax.estimated_payments.{k}")
        for k in tax.get("options", {}) or {}:
            if k not in _TAX_OPTIONS_KEYS:
                bad.add(f"tax.options.{k}")
        for k in tax.get("accounts", {}) or {}:
            if k not in _TAX_ACCOUNTS_KEYS:
                bad.add(f"tax.accounts.{k}")
        for k in tax.get("safe_harbor", {}) or {}:
            if k not in _TAX_SAFE_HARBOR_KEYS:
                bad.add(f"tax.safe_harbor.{k}")
        for k in tax.get("rates", {}) or {}:
            if k not in _TAX_RATES_KEYS:
                bad.add(f"tax.rates.{k}")
    elif section == "monarch":
        monarch = data.get("monarch", data)
        for k in monarch:
            if k not in _MONARCH_TOP_KEYS:
                bad.add(f"monarch.{k}")
        for k in monarch.get("sync", {}) or {}:
            if k not in _MONARCH_SYNC_KEYS:
                bad.add(f"monarch.sync.{k}")
        for k in monarch.get("tags", {}) or {}:
            if k not in _MONARCH_TAG_KEYS:
                bad.add(f"monarch.tags.{k}")
        for prof in (monarch.get("profiles") or {}).values():
            for k in prof:
                if k not in _MONARCH_PROFILE_KEYS:
                    bad.add(f"monarch.profiles.*.{k}")
    return bad


def _toml_table(value: Any) -> dict:
    """A TOML section for the unknown-key walk; the importer refuses a non-table one by name."""
    return value if isinstance(value, dict) else {}


def _extract_section_data(parsed: dict, section: str) -> dict | None:
    """Extract the section payload from a parsed TOML dict.

    Invoicing accepts two forms: bare top-level keys (`accounting_path`,
    `[clients.X]`, ...) or a wrapped `[invoicing]` block. Unknown
    top-level keys are kept in the bare form so the strict-mode check
    in :func:`_unknown_keys` can flag them. Mixing the two forms is an
    explicit error.
    """
    if section == "invoicing":
        bare_keys = (
            "accounting_path", "invoice_output", "next_invoice_number",
            "default_entity", "currency", "default_ar_account",
            "default_bank_account", "notifications", "days_until_overdue",
            "companies", "company", "clients", "services",
        )
        bare = {
            k: v for k, v in parsed.items()
            if k in bare_keys or k not in ("tax", "monarch", "invoicing")
        }
        wrapped_block = parsed.get("invoicing")
        wrapped = (
            dict(wrapped_block) if isinstance(wrapped_block, dict) else None
        )
        # Drop the bare entries that are actually known top-level keys,
        # leaving any unknowns intact for strict-mode detection.
        bare_filtered = {
            k: v for k, v in parsed.items()
            if k in bare_keys
        }
        unknown_top = {
            k: v for k, v in parsed.items()
            if k not in bare_keys and k not in ("tax", "monarch", "invoicing")
        }
        if wrapped is not None and bare_filtered:
            raise ValueError(
                "invoicing section has both a top-level [invoicing] wrapper "
                "and bare top-level invoicing keys (companies/clients/...). "
                "Pick one form.",
            )
        if wrapped is not None:
            invoicing = dict(wrapped)
            # Don't lose top-level unknowns when the wrapper form is used.
            invoicing.update(unknown_top)
        else:
            invoicing = bare
        return invoicing if invoicing else None
    if section == "tax":
        if "tax" in parsed and isinstance(parsed["tax"], dict):
            return {"tax": parsed["tax"]}
        return None
    if section == "monarch":
        if "monarch" in parsed and isinstance(parsed["monarch"], dict):
            return {"monarch": parsed["monarch"]}
        return None
    return None


def _compute_section_diff(
    ctx, section: str, data: dict, replace: bool,
) -> list[tuple[str, str]]:
    """Return [(state, description)] tuples that describe what import will do."""
    out: list[tuple[str, str]] = []
    if section == "invoicing":
        incoming = config_store.invoicing_config_from_toml_dict(data)
        cfg_new = _prepare_invoicing_import(ctx, data, replace)
        cfg_cur = config_store.load_invoicing(ctx.db_path)
        for key in incoming.companies:
            comp = cfg_new.companies[key]
            cur = cfg_cur.companies.get(key)
            if cur is None:
                out.append(("created", f"company key={key}"))
            elif _company_eq(cur, comp):
                out.append(("noop", f"company key={key}"))
            else:
                out.append(("updated", f"company key={key}"))
        for key, client in incoming.clients.items():
            cur = cfg_cur.clients.get(key)
            if cur is None:
                out.append(("created", f"client key={key}"))
            elif _client_eq(cur, client):
                out.append(("noop", f"client key={key}"))
            else:
                out.append(("updated", f"client key={key}"))
        for key, svc in incoming.services.items():
            cur = cfg_cur.services.get(key)
            if cur is None:
                out.append(("created", f"service key={key} rate={svc.rate}"))
            elif _service_eq(cur, svc):
                out.append(("noop", f"service key={key}"))
            else:
                out.append(("updated", f"service key={key}"))
    elif section == "tax":
        cfg_new = _tax_config_for_import(data)
        out.append(("updated", f"tax_year={cfg_new.tax_year} filing_status={cfg_new.filing_status}"))
        if any(v is not None for v in (
            cfg_new.federal_brackets, cfg_new.state_brackets,
            cfg_new.federal_standard_deduction, cfg_new.state_standard_deduction,
            cfg_new.ss_wage_base, cfg_new.ss_rate,
            cfg_new.medicare_rate, cfg_new.se_taxable_fraction,
        )):
            out.append(("updated", f"year_rates year={cfg_new.tax_year}"))
        for p in cfg_new.se_income_accounts:
            out.append(("created", f"pattern kind=se_income pattern={p}"))
        for p in cfg_new.se_expense_accounts:
            out.append(("created", f"pattern kind=se_expense pattern={p}"))
    elif section == "monarch":
        cfg_new = config_store.monarch_config_from_toml_dict(data)
        cfg_cur = config_store.load_monarch(ctx.db_path)
        cur_profiles = {p.name: p for p in cfg_cur.profiles}
        for p in cfg_new.profiles:
            cur = cur_profiles.get(p.name)
            if cur is None:
                out.append(("created", f"profile name={p.name} ledger={p.ledger}"))
            elif cur.ledger == p.ledger:
                out.append(("noop", f"profile name={p.name}"))
            else:
                out.append(("updated", f"profile name={p.name}"))
            for monarch_name, account in p.accounts.items():
                out.append(("created", f"account_map profile={p.name} {monarch_name}={account}"))
            for category, account in p.categories.items():
                out.append(("created", f"category_map profile={p.name} {category}={account}"))
            for tag in p.tags.include:
                out.append(("created", f"tag_filter profile={p.name} kind=include tag={tag}"))
            for tag in p.tags.exclude:
                out.append(("created", f"tag_filter profile={p.name} kind=exclude tag={tag}"))
    return out


def _company_eq(a, b) -> bool:
    return all(getattr(a, k) == getattr(b, k) for k in (
        "name", "address", "email", "payment_instructions", "logo",
        "ar_account", "bank_account", "currency",
        "payment_detection_enabled", "payment_detection_ledger",
        "payment_detection_income_account", *vat.ENTITY_TAX_FIELDS,
    ))


def _client_eq(a, b) -> bool:
    return all(getattr(a, k) == getattr(b, k) for k in (
        "name", "address", "email", "terms", "ar_account", "entity",
        "schedule", "schedule_day", "reminder_days", "notifications",
        "days_until_overdue", "ledger_posting", "bundles", "separate",
        *vat.CLIENT_TAX_FIELDS,
    ))


def _service_eq(a, b) -> bool:
    return all(getattr(a, k) == getattr(b, k) for k in (
        "display_name", "rate", "type", "income_account", *vat.SERVICE_TAX_FIELDS,
    ))


def _prepare_invoicing_import(ctx, data: dict, replace: bool):
    from istota.money.invoice_review import validate_payment_detection

    # The settings page's rule for the output folder (ISSUE-775), checked
    # alone: the other scalars keep this import's sanitize-not-raise rule.
    if "invoice_output" in data:
        config_store.check_invoicing_scalars({"invoice_output": data["invoice_output"]})
    previous = config_store.load_invoicing(ctx.db_path)
    incoming = config_store.invoicing_config_from_toml_dict(data)
    cfg = incoming if replace else _merge_invoicing(ctx.db_path, data)
    for key in incoming.companies:
        company = cfg.companies[key]
        company.payment_detection_ledger = validate_payment_detection(
            company, ctx.ledgers, previous=previous.companies.get(key),
        )
    return cfg


def _apply_section_import(ctx, section: str, data: dict, replace: bool) -> None:
    """Apply a section's import.

    With ``replace=True`` the in-scope collections are truncated and the
    full new config is written. With ``replace=False`` (merge) we read
    the existing DB config, overlay only the keys actually present in
    the imported TOML (so dataclass defaults from missing keys don't
    clobber existing scalars), and write back.
    """
    if section == "invoicing":
        cfg = _prepare_invoicing_import(ctx, data, replace)
        config_store.save_invoicing(ctx.db_path, cfg, replace_collections=replace)
    elif section == "tax":
        if replace:
            cfg = _tax_config_for_import(data)
            config_store.save_tax(ctx.db_path, cfg, replace_collections=True,
                                  write_overrides=True)
        else:
            cfg = _merge_tax(ctx.db_path, data)
            config_store.save_tax(ctx.db_path, cfg, replace_collections=False,
                                  write_overrides=True)
    elif section == "monarch":
        if replace:
            cfg = config_store.monarch_config_from_toml_dict(data)
            config_store.save_monarch(ctx.db_path, cfg, replace_collections=True)
        else:
            cfg = _merge_monarch(ctx.db_path, data)
            config_store.save_monarch(ctx.db_path, cfg, replace_collections=False)


def _merge_invoicing(db_path, data: dict):
    """Merge imported invoicing TOML into existing DB config.

    Scalars not present in the TOML stay at their existing DB values.
    Companies / clients / services from the TOML are upserted onto the
    existing collections (no truncation).
    """
    existing = config_store.load_invoicing(db_path)
    incoming = config_store.invoicing_config_from_toml_dict(data)

    merged = existing
    scalar_keys = (
        "accounting_path", "invoice_output", "next_invoice_number",
        "default_entity", "currency", "default_ar_account",
        "default_bank_account", "notifications", "days_until_overdue",
    )
    for key in scalar_keys:
        if key in data:
            setattr(merged, key, getattr(incoming, key))
    # company-level: TOML companies merge into existing
    raw_companies = data.get("companies") or {"default": data.get("company", {})}
    for key, comp in incoming.companies.items():
        previous = merged.companies.get(key)
        if previous is not None:
            fields = {
                field: getattr(comp, field) for field in _INVOICING_COMPANY_KEYS
                if field in raw_companies[key]
            }
            comp = replace_dataclass(previous, **fields)
        merged.companies[key] = comp
    for key, client in incoming.clients.items():
        merged.clients[key] = client
    for key, svc in incoming.services.items():
        merged.services[key] = svc
    if merged.companies and merged.default_entity not in merged.companies:
        merged.default_entity = next(iter(merged.companies))
    merged.company = (
        merged.companies.get(merged.default_entity)
        or next(iter(merged.companies.values()), merged.company)
    )
    return merged


def _tax_config_for_import(data: dict):
    return config_store.checked_tax_config_from_toml(data)


def _merge_tax(db_path, data: dict):
    """Merge imported tax TOML into existing DB config."""
    existing = config_store.load_tax(db_path)
    tax_data = data.get("tax", data) or {}
    incoming = _tax_config_for_import(data)

    # Captured before any overlay: these are the coordinates the schedule
    # overrides now sitting on `existing` were actually read under.
    loaded_year, loaded_status, loaded_state = (
        existing.tax_year, existing.filing_status, existing.state,
    )

    if "filing_status" in tax_data:
        existing.filing_status = incoming.filing_status
    if "tax_year" in tax_data:
        existing.tax_year = incoming.tax_year
    if "state" in tax_data:
        existing.state = incoming.state

    for who in config_store.EARNERS:
        for field in config_store.earner_inputs_from_toml(tax_data, who):
            setattr(getattr(existing, who), field, getattr(getattr(incoming, who), field))

    est = tax_data.get("estimated_payments") or {}
    if "federal" in est:
        existing.federal_estimated_paid = incoming.federal_estimated_paid
    if "state" in est:
        existing.state_estimated_paid = incoming.state_estimated_paid

    options = tax_data.get("options") or {}
    if "enable_qbi_deduction" in options:
        existing.enable_qbi_deduction = incoming.enable_qbi_deduction

    safe = tax_data.get("safe_harbor") or {}
    if "prior_year_federal_tax" in safe:
        existing.prior_year_federal_tax = incoming.prior_year_federal_tax
    if "prior_year_state_tax" in safe:
        existing.prior_year_state_tax = incoming.prior_year_state_tax
    if "prior_year_agi" in safe:
        existing.prior_year_agi = incoming.prior_year_agi
    if "prior_year_state_agi" in safe:
        existing.prior_year_state_agi = incoming.prior_year_state_agi

    accounts = tax_data.get("accounts") or {}
    if "se_income" in accounts:
        existing.se_income_accounts = list(incoming.se_income_accounts)
    if "se_expenses" in accounts:
        existing.se_expense_accounts = list(incoming.se_expense_accounts)

    rates = tax_data.get("rates") or {}
    rate_field_map = {
        "ss_wage_base": "ss_wage_base",
        "ss_rate": "ss_rate",
        "medicare_rate": "medicare_rate",
        "se_taxable_fraction": "se_taxable_fraction",
        "federal_standard_deduction": "federal_standard_deduction",
        "state_standard_deduction": "state_standard_deduction",
        "federal_brackets": "federal_brackets",
        "state_brackets": "state_brackets",
    }
    # Coordinates the schedule overrides on `existing` were loaded under. If
    # the incoming TOML moves any of them, those values belong to the *old*
    # coordinates and must not be carried across — `config import` is the one
    # path that opts into `write_overrides=True`, so carrying them is exactly
    # the copy-forward this table's filing-status dimension exists to prevent.
    coordinates_moved = (
        existing.tax_year != loaded_year
        or existing.filing_status != loaded_status
        or existing.state != loaded_state
    )
    if coordinates_moved:
        existing.federal_brackets = None
        existing.federal_standard_deduction = None
        existing.state_brackets = None
        existing.state_standard_deduction = None
    # The payroll scalars are keyed on the year alone (ISSUE-1153).
    if existing.tax_year != loaded_year:
        existing.ss_wage_base = None
        existing.ss_rate = None
        existing.medicare_rate = None
        existing.se_taxable_fraction = None

    for toml_key, attr in rate_field_map.items():
        if toml_key in rates:
            setattr(existing, attr, getattr(incoming, attr))

    return existing


def _merge_monarch(db_path, data: dict):
    """Merge imported monarch TOML into existing DB config."""
    existing = config_store.load_monarch(db_path)
    monarch_data = (data.get("monarch") or {})
    incoming = config_store.monarch_config_from_toml_dict(data)

    sync = monarch_data.get("sync") or {}
    if "lookback_days" in sync:
        existing.sync.lookback_days = incoming.sync.lookback_days
    if "default_account" in sync:
        existing.sync.default_account = incoming.sync.default_account
    if "recategorize_account" in sync:
        existing.sync.recategorize_account = incoming.sync.recategorize_account

    # Profiles: upsert into the existing list by name.
    by_name = {p.name: p for p in existing.profiles}
    for p in incoming.profiles:
        by_name[p.name] = p
    existing.profiles = list(by_name.values())

    if "accounts" in monarch_data:
        existing.accounts.update(incoming.accounts)
    if "categories" in monarch_data:
        existing.categories.update(incoming.categories)
    tags = monarch_data.get("tags") or {}
    if "include" in tags:
        existing.tags.include = list(incoming.tags.include)
    if "exclude" in tags:
        existing.tags.exclude = list(incoming.tags.exclude)

    return existing


def _config_export(args, istota_config) -> int:
    ctx = _load_user_ctx(istota_config, args.user)
    import tomli_w
    if args.section:
        body = _section_to_dict(ctx, args.section)
        if args.section in ("tax", "monarch"):
            # Already wrapped in [tax] / [monarch] from the to_toml_dict.
            text = tomli_w.dumps(_clean_for_toml(body))
        else:
            text = tomli_w.dumps(_clean_for_toml(body))
    else:
        combined: dict[str, Any] = {}
        inv = config_store.invoicing_to_toml_dict(
            config_store.load_invoicing(ctx.db_path),
        )
        if inv:
            combined["invoicing"] = inv
        tax = config_store.tax_to_toml_dict(config_store.load_tax(ctx.db_path))
        if tax.get("tax"):
            combined["tax"] = tax["tax"]
        mon = config_store.monarch_to_toml_dict(
            config_store.load_monarch(ctx.db_path),
        )
        if mon.get("monarch"):
            combined["monarch"] = mon["monarch"]
        text = tomli_w.dumps(_clean_for_toml(combined))
    if args.file:
        Path(args.file).write_text(text)
    else:
        print(text, end="")
    return 0


def _config_diff(args, istota_config) -> int:
    ctx = _load_user_ctx(istota_config, args.user)
    parsed = tomli.loads(Path(args.file).read_text())
    section = args.section or _detect_section(parsed)
    if section is None:
        return _print_error("could not detect section; pass --section")
    section_data = _extract_section_data(parsed, section)
    if section_data is None:
        return _print_error(f"no {section} data in file")
    print(f"section={section}")
    for state, msg in _compute_section_diff(ctx, section, section_data, replace=False):
        _print_state(state, msg)
    return 0


# =============================================================================
# Granular mutators: client / company / service
# =============================================================================


def _add_tax_flags(parser, tax_fields: dict) -> None:
    """One flag per tax field `core/vat.py` lists: `--tax-id`, `--is-business/--no-is-business`.

    Values pass through untouched, so the config store's own checks are the
    only ones; an empty value clears a field.
    """
    for name, default in tax_fields.items():
        flag = "--" + name.replace("_", "-")
        if isinstance(default, bool):
            parser.add_argument(flag, action=argparse.BooleanOptionalAction, default=None)
        else:
            parser.add_argument(flag, metavar=name.upper())


def _tax_fields_from_args(args, tax_fields: dict) -> dict:
    return {
        name: getattr(args, name) for name in tax_fields if getattr(args, name, None) is not None
    }


def _add_client(sub) -> None:
    p = sub.add_parser("client", help="Manage invoicing clients")
    s = p.add_subparsers(dest="client_action", required=True)
    for action in ("add", "update"):
        a = s.add_parser(action, help=f"{action} a client")
        a.add_argument("--user", "-u", required=True)
        a.add_argument("--key", required=True)
        a.add_argument("--name")
        a.add_argument("--address")
        a.add_argument("--email")
        a.add_argument("--terms")
        a.add_argument("--ar-account")
        a.add_argument("--entity")
        a.add_argument("--schedule")
        a.add_argument("--day", type=int)
        a.add_argument("--reminder-days", type=int)
        a.add_argument("--notifications")
        a.add_argument("--days-until-overdue", type=int)
        a.add_argument("--ledger-posting", action="store_true", default=None)
        a.add_argument("--no-ledger-posting", dest="ledger_posting",
                       action="store_false", default=None)
        a.add_argument("--separate-json")
        a.add_argument("--bundles-json")
        _add_tax_flags(a, vat.CLIENT_TAX_FIELDS)
    rm = s.add_parser("remove", help="Delete a client")
    rm.add_argument("--user", "-u", required=True)
    rm.add_argument("--key", required=True)
    ls = s.add_parser("list", help="List clients")
    ls.add_argument("--user", "-u", required=True)
    ls.add_argument("--format", choices=("table", "json", "toml"), default="table")


def _client_dispatch(args, istota_config) -> int:
    a = args.client_action
    ctx = _load_user_ctx(istota_config, args.user)
    if a == "remove":
        ok = config_store.delete_client(ctx.db_path, args.key)
        _print_state("noop" if not ok else "removed", f"client key={args.key}")
        return 0
    if a == "list":
        cfg = config_store.load_invoicing(ctx.db_path)
        return _print_clients(cfg, args.format)

    fields: dict[str, Any] = {}
    for k in ("name", "address", "email", "terms", "ar_account", "entity",
              "schedule", "notifications"):
        v = getattr(args, k.replace("ar_account", "ar_account"), None)
        if v is not None:
            fields[k] = v
    for k in ("day", "reminder_days", "days_until_overdue"):
        v = getattr(args, k, None)
        if v is not None:
            fields[
                "schedule_day" if k == "day" else k
            ] = v
    if args.ledger_posting is not None:
        fields["ledger_posting"] = args.ledger_posting
    if args.separate_json:
        fields["separate"] = json.loads(args.separate_json)
    if args.bundles_json:
        fields["bundles"] = json.loads(args.bundles_json)
    fields.update(_tax_fields_from_args(args, vat.CLIENT_TAX_FIELDS))

    client, state = config_store.upsert_client(ctx.db_path, args.key, **fields)
    _print_state(state, f"client key={args.key}")
    return 0


def _print_clients(cfg, fmt: str) -> int:
    if fmt == "json":
        print(json.dumps(
            [{"key": c.key, "name": c.name, "entity": c.entity, "terms": c.terms,
              "schedule": c.schedule}
             for c in cfg.clients.values()],
            indent=2, ensure_ascii=False,
        ))
    elif fmt == "toml":
        import tomli_w
        out = {k: _client_to_toml_dict(c) for k, c in sorted(cfg.clients.items())}
        print(tomli_w.dumps({"clients": out}), end="")
    else:
        print(f"{'KEY':20} {'NAME':30} {'ENTITY':15} {'SCHEDULE':12} {'TERMS':10}")
        for c in cfg.clients.values():
            print(f"{c.key:20} {c.name:30} {c.entity or '':15} {c.schedule:12} {str(c.terms):10}")
    return 0


def _client_to_toml_dict(c) -> dict:
    out: dict[str, Any] = {"name": c.name}
    for k in ("address", "email", "ar_account", "entity"):
        v = getattr(c, k)
        if v:
            out[k] = v
    if c.terms not in ("", 30):
        out["terms"] = c.terms
    inv: dict[str, Any] = {}
    if c.schedule and c.schedule != "on-demand":
        inv["schedule"] = c.schedule
    if c.schedule_day != 1:
        inv["day"] = c.schedule_day
    if c.bundles:
        inv["bundles"] = c.bundles
    if c.separate:
        inv["separate"] = c.separate
    if inv:
        out["invoicing"] = inv
    return out


def _add_company(sub) -> None:
    p = sub.add_parser("company", help="Manage invoicing companies")
    s = p.add_subparsers(dest="company_action", required=True)
    for action in ("add", "update", "ensure"):
        a = s.add_parser(action, help=f"{action} a company")
        a.add_argument("--user", "-u", required=True)
        a.add_argument("--key", required=True)
        a.add_argument("--name")
        a.add_argument("--address")
        a.add_argument("--email")
        a.add_argument("--payment-instructions")
        a.add_argument("--logo")
        a.add_argument("--ar-account")
        a.add_argument("--bank-account")
        a.add_argument("--currency")
        a.add_argument("--payment-detection-enabled", action=argparse.BooleanOptionalAction,
                       default=None)
        a.add_argument("--payment-detection-ledger")
        a.add_argument("--payment-detection-income-account")
        _add_tax_flags(a, vat.ENTITY_TAX_FIELDS)
    rm = s.add_parser("remove", help="Delete a company")
    rm.add_argument("--user", "-u", required=True)
    rm.add_argument("--key", required=True)
    s.add_parser("list", help="List companies").add_argument(
        "--user", "-u", required=True,
    )


def _company_dispatch(args, istota_config) -> int:
    a = args.company_action
    ctx = _load_user_ctx(istota_config, args.user)
    if a == "remove":
        from istota.money import config_refs
        blocked = _blocked_by_references(config_refs.entity_references, ctx, args.key)
        if blocked is not None:
            return blocked
        ok = config_store.delete_company(ctx.db_path, args.key)
        _print_state("noop" if not ok else "removed", f"company key={args.key}")
        return 0
    if a == "list":
        for c in config_store.list_companies(ctx.db_path):
            print(f"{c.key:20} {c.name:30} {c.bank_account or '':30}")
        return 0
    fields: dict[str, Any] = {}
    for cli_field, db_field in (
        ("name", "name"), ("address", "address"), ("email", "email"),
        ("payment_instructions", "payment_instructions"),
        ("logo", "logo"), ("ar_account", "ar_account"),
        ("bank_account", "bank_account"), ("currency", "currency"),
        ("payment_detection_enabled", "payment_detection_enabled"),
        ("payment_detection_ledger", "payment_detection_ledger"),
        ("payment_detection_income_account", "payment_detection_income_account"),
    ):
        v = getattr(args, cli_field, None)
        if v is not None:
            fields[db_field] = v
    fields.update(_tax_fields_from_args(args, vat.ENTITY_TAX_FIELDS))
    from istota.money.core.models import CompanyConfig
    from istota.money.invoice_review import validate_payment_detection

    previous = config_store.load_invoicing(ctx.db_path).companies.get(args.key)
    merged = replace_dataclass(previous or CompanyConfig(name="", key=args.key), **fields)
    fields["payment_detection_ledger"] = validate_payment_detection(
        merged, ctx.ledgers, previous=previous,
    )
    _, state = config_store.upsert_company(ctx.db_path, args.key, **fields)
    _print_state(state, f"company key={args.key}")
    from istota.money.invoice_review import (
        match_open_invoices, notice_publisher, turns_detection_on,
    )
    merged = replace_dataclass(merged, payment_detection_ledger=fields["payment_detection_ledger"])
    if turns_detection_on(merged, previous) and ctx.data_dir is not None:
        # Credits already in the ledger are matched now (ISSUE-1285).
        summary = match_open_invoices(
            config_store.load_invoicing(ctx.db_path), ctx.data_dir, ctx.db_path, ctx.ledgers,
            publish=notice_publisher(
                istota_config, getattr(istota_config, "db_path", None), args.user,
            ),
        )
        for match in summary.get("matched", []):
            print(f"matched {match['invoice_number']} to the credit of {match['date']}")
        if summary.get("review"):
            print(f"{len(summary['review'])} credit(s) need review: invoice review list")
    return 0


def _add_service(sub) -> None:
    p = sub.add_parser("service", help="Manage invoicing services")
    s = p.add_subparsers(dest="service_action", required=True)
    for action in ("add", "update"):
        a = s.add_parser(action, help=f"{action} a service")
        a.add_argument("--user", "-u", required=True)
        a.add_argument("--key", required=True)
        a.add_argument("--display-name")
        a.add_argument("--rate", type=float)
        a.add_argument("--type", choices=("hours", "days", "flat", "other"))
        a.add_argument("--income-account")
        _add_tax_flags(a, vat.SERVICE_TAX_FIELDS)
    rm = s.add_parser("remove", help="Delete a service")
    rm.add_argument("--user", "-u", required=True)
    rm.add_argument("--key", required=True)
    s.add_parser("list", help="List services").add_argument(
        "--user", "-u", required=True,
    )


def _service_dispatch(args, istota_config) -> int:
    a = args.service_action
    ctx = _load_user_ctx(istota_config, args.user)
    if a == "remove":
        from istota.money import config_refs
        blocked = _blocked_by_references(config_refs.service_references, ctx, args.key)
        if blocked is not None:
            return blocked
        ok = config_store.delete_service(ctx.db_path, args.key)
        _print_state("noop" if not ok else "removed", f"service key={args.key}")
        return 0
    if a == "list":
        cfg = config_store.load_invoicing(ctx.db_path)
        for s in cfg.services.values():
            print(f"{s.key:20} {s.display_name:30} {s.type:8} {s.rate:>10.2f}")
        return 0
    fields: dict[str, Any] = {}
    for cli_field, db_field in (
        ("display_name", "display_name"), ("rate", "rate"),
        ("type", "type"), ("income_account", "income_account"),
    ):
        v = getattr(args, cli_field, None)
        if v is not None:
            fields[db_field] = v
    fields.update(_tax_fields_from_args(args, vat.SERVICE_TAX_FIELDS))
    _, state = config_store.upsert_service(ctx.db_path, args.key, **fields)
    _print_state(state, f"service key={args.key}")
    return 0


# =============================================================================
# Tax
# =============================================================================


# `tax set`'s W-2 flags: the same five for each spouse, `--spouse-` prefixed
# for the spouse's. (flag, EarnerInputs field, argparse type).
_EARNER_W2_FLAGS = (
    ("w2-income", "wages", float),
    ("w2-ss-wages", "ss_wages", float),
    ("w2-federal-withholding", "federal_withholding", float),
    ("w2-state-withholding", "state_withholding", float),
    ("w2-months", "w2_months", int),
)
_EARNER_FLAG_PREFIX = {"you": "", "spouse": "spouse-"}


def _add_tax(sub) -> None:
    p = sub.add_parser("tax", help="Manage tax config")
    s = p.add_subparsers(dest="tax_action", required=True)

    setp = s.add_parser("set", help="Set scalar tax fields")
    setp.add_argument("--user", "-u", required=True)
    setp.add_argument("--filing-status", choices=config_store.FILING_STATUSES)
    setp.add_argument("--tax-year", type=int)
    setp.add_argument(
        "--state",
        help='Two-letter state code, or "" for no state tax',
    )
    for who, prefix in _EARNER_FLAG_PREFIX.items():
        whose = "your" if who == "you" else "your spouse's"
        for flag, _field, kind in _EARNER_W2_FLAGS:
            if flag == "w2-ss-wages":
                ss = setp.add_mutually_exclusive_group()
                ss.add_argument(
                    f"--{prefix}{flag}", type=kind,
                    help=f"Social Security wages (W-2 box 3) on {whose} W-2",
                )
                ss.add_argument(
                    f"--clear-{prefix}{flag}", action="store_true",
                    help=f"Take {whose} Social Security wages to be the same as wages",
                )
            else:
                setp.add_argument(f"--{prefix}{flag}", type=kind)
    setp.add_argument(
        "--spouse-se-income-ytd", type=float,
        help="Your spouse's own net SE income, year to date (yours is the ledger's)",
    )
    setp.add_argument("--federal-estimated-paid", type=float)
    setp.add_argument("--state-estimated-paid", type=float)
    setp.add_argument("--enable-qbi-deduction", action="store_true", default=None)
    setp.add_argument("--no-qbi-deduction", dest="enable_qbi_deduction",
                      action="store_false", default=None)
    setp.add_argument("--prior-year-federal-tax", type=float)
    setp.add_argument("--prior-year-state-tax", type=float)
    agi = setp.add_mutually_exclusive_group()
    agi.add_argument(
        "--prior-year-agi", type=float,
        help=(
            "AGI on last year's return; over $150,000 ($75,000 married filing "
            "separately) the safe harbor is 110%%"
        ),
    )
    agi.add_argument(
        "--clear-prior-year-agi", action="store_true",
        help="Forget the prior-year AGI (the safe harbor then assumes 110%%)",
    )
    state_agi = setp.add_mutually_exclusive_group()
    state_agi.add_argument(
        "--prior-year-state-agi", type=float,
        help=(
            "State AGI on last year's state return, for a state whose safe "
            "harbor is measured on it (California, Iowa, Kentucky); unset, "
            "federal AGI is used"
        ),
    )
    state_agi.add_argument(
        "--clear-prior-year-state-agi", action="store_true",
        help="Forget the prior-year state AGI (federal AGI then stands in)",
    )

    rates = s.add_parser("rates", help="Manage year-keyed rates")
    rs = rates.add_subparsers(dest="rates_action", required=True)
    rset = rs.add_parser("set", help="Upsert tax_year_rates row")
    rset.add_argument("--user", "-u", required=True)
    rset.add_argument("--year", type=int, required=True)
    rset.add_argument("--ss-wage-base", type=float)
    rset.add_argument("--ss-rate", type=float)
    rset.add_argument("--medicare-rate", type=float)
    rset.add_argument("--se-taxable-fraction", type=float)
    rrm = rs.add_parser("remove", help="Delete a year row")
    rrm.add_argument("--user", "-u", required=True)
    rrm.add_argument("--year", type=int, required=True)
    rls = rs.add_parser("list", help="List year rows")
    rls.add_argument("--user", "-u", required=True)

    pat = s.add_parser("pattern", help="Manage SE account patterns")
    ps = pat.add_subparsers(dest="pattern_action", required=True)
    padd = ps.add_parser("add")
    padd.add_argument("--user", "-u", required=True)
    padd.add_argument("--kind", choices=("se_income", "se_expense"), required=True)
    padd.add_argument("--pattern", required=True)
    prm = ps.add_parser("remove")
    prm.add_argument("--user", "-u", required=True)
    prm.add_argument("--kind", choices=("se_income", "se_expense"), required=True)
    prm.add_argument("--pattern", required=True)
    ps.add_parser("list").add_argument("--user", "-u", required=True)

    acc = s.add_parser(
        "accounts",
        help="The tax ledger's accounts each SE pattern counts, and those none counts",
    )
    acc.add_argument("--user", "-u", required=True)
    acc.add_argument("--year", type=int, help="Tax year (default: the configured one)")

    # Brackets and standard deductions, keyed on the three dimensions they
    # actually have. `rates` keeps the payroll scalars, which are genuinely
    # federal, year-keyed and status-agnostic.
    sched = s.add_parser(
        "schedule", help="Manage bracket / standard-deduction overrides",
    )
    ss_ = sched.add_subparsers(dest="schedule_action", required=True)
    sset = ss_.add_parser("set", help="Upsert a bracket/deduction override")
    sset.add_argument("--user", "-u", required=True)
    sset.add_argument("--year", type=int, required=True)
    sset.add_argument(
        "--jurisdiction", required=True,
        help="'federal' or a two-letter state code",
    )
    sset.add_argument(
        "--filing-status", required=True, choices=config_store.FILING_STATUSES,
    )
    sset.add_argument("--standard-deduction", type=float)
    sset.add_argument(
        "--brackets-json",
        help='JSON array of [threshold, rate] pairs, e.g. \'[[0,0.04],[100000,0.06]]\'',
    )
    srm = ss_.add_parser("remove", help="Drop an override, reverting to bundled")
    srm.add_argument("--user", "-u", required=True)
    srm.add_argument("--year", type=int, required=True)
    srm.add_argument("--jurisdiction", required=True)
    srm.add_argument(
        "--filing-status", required=True, choices=config_store.FILING_STATUSES,
    )
    sls = ss_.add_parser("list", help="List stored overrides")
    sls.add_argument("--user", "-u", required=True)


def _tax_dispatch(args, istota_config) -> int:
    a = args.tax_action
    if a == "set":
        return _tax_set(args, istota_config)
    if a == "rates":
        return _tax_rates_dispatch(args, istota_config)
    if a == "schedule":
        return _tax_schedule_dispatch(args, istota_config)
    if a == "pattern":
        return _tax_pattern_dispatch(args, istota_config)
    if a == "accounts":
        return _tax_accounts(args, istota_config)
    return _print_error(f"unknown tax action: {a}")


_UNAVAILABLE = {
    "no_tax_ledger": "no ledger is used for tax calculations; set one with "
                     "`istota money ledgers tax --name NAME`",
    "tax_ledger_missing": "the tax ledger's file is gone",
}


def _tax_accounts(args, istota_config) -> int:
    from istota.money.core.tax import se_accounts_view

    ctx = _load_user_ctx(istota_config, args.user)
    name, path, reason = config_store.resolve_tax_ledger(ctx.db_path, ctx.ledgers)
    if path is None:
        return _print_error(_UNAVAILABLE[reason])
    config = config_store.load_tax(ctx.db_path)
    year = args.year or config.tax_year
    view = se_accounts_view(path, config, year)
    print(f"Tax ledger: {name}, {year}")
    for kind in ("se_income", "se_expense"):
        print(f"\n{kind}")
        for entry in view["patterns"][kind]:
            print(f"  {entry['pattern']}  {entry['amount']:,.2f}")
            for account in entry["accounts"]:
                print(f"    {account['account']}  {account['amount']:,.2f}")
            if not entry["accounts"]:
                print("    (matches no account)")
    print("\nNot counted")
    for account in view["uncounted"]:
        print(f"  {account['account']}  {account['amount']:,.2f}")
    if not view["uncounted"]:
        print("  (none)")
    return 0


def _tax_schedule_dispatch(args, istota_config) -> int:
    sa = args.schedule_action
    ctx = _load_user_ctx(istota_config, args.user)
    if sa == "list":
        for row in config_store.list_tax_schedules(ctx.db_path):
            print(json.dumps(row, indent=2, ensure_ascii=False))
        return 0

    label = (
        f"schedule year={args.year} jurisdiction={args.jurisdiction} "
        f"filing_status={args.filing_status}"
    )
    try:
        if sa == "remove":
            ok = config_store.delete_tax_schedule(
                ctx.db_path, args.year, args.jurisdiction, args.filing_status,
            )
            _print_state("removed" if ok else "noop", label)
            return 0
        # An absent flag leaves the field alone; `--brackets-json null` (or
        # `remove`) is how you revert one to the bundled value.
        brackets = (
            json.loads(args.brackets_json)
            if args.brackets_json is not None else config_store.UNSET
        )
        std_ded = (
            args.standard_deduction
            if args.standard_deduction is not None else config_store.UNSET
        )
        state = config_store.upsert_tax_schedule(
            ctx.db_path, args.year, args.jurisdiction, args.filing_status,
            brackets=brackets, standard_deduction=std_ded,
        )
    except ValueError as exc:
        return _print_error(str(exc))
    except json.JSONDecodeError as exc:
        return _print_error(f"--brackets-json is not valid JSON: {exc}")
    _print_state(state, label)
    return 0


def _tax_set(args, istota_config) -> int:
    ctx = _load_user_ctx(istota_config, args.user)
    cfg = config_store.load_tax(ctx.db_path)
    before = _tax_snapshot(cfg)
    try:
        given = {"filing_status": args.filing_status, "tax_year": args.tax_year, "state": args.state}
        state = config_store.validate_tax_scalars(
            **{k: v for k, v in given.items() if v is not None},
        )
    except ValueError as exc:
        return _print_error(str(exc))
    if args.filing_status is not None:
        cfg.filing_status = args.filing_status
    if args.tax_year is not None:
        cfg.tax_year = args.tax_year
    if state is not config_store.UNSET:
        # "" is a real choice (no state tax), so `is not None` rather than a
        # truthiness check — otherwise the state could never be cleared.
        cfg.state = state
    for who, prefix in _EARNER_FLAG_PREFIX.items():
        earner = getattr(cfg, who)
        for flag, field, _kind in _EARNER_W2_FLAGS:
            value = getattr(args, (prefix + flag).replace("-", "_"))
            if value is not None:
                setattr(earner, field, value)
        if getattr(args, ("clear-" + prefix + "w2-ss-wages").replace("-", "_")):
            earner.ss_wages = None
    if args.spouse_se_income_ytd is not None:
        cfg.spouse.se_income_ytd = args.spouse_se_income_ytd
    if args.federal_estimated_paid is not None:
        cfg.federal_estimated_paid = args.federal_estimated_paid
    if args.state_estimated_paid is not None:
        cfg.state_estimated_paid = args.state_estimated_paid
    if args.enable_qbi_deduction is not None:
        cfg.enable_qbi_deduction = args.enable_qbi_deduction
    if args.prior_year_federal_tax is not None:
        cfg.prior_year_federal_tax = args.prior_year_federal_tax
    if args.prior_year_state_tax is not None:
        cfg.prior_year_state_tax = args.prior_year_state_tax
    if args.prior_year_agi is not None:
        cfg.prior_year_agi = args.prior_year_agi
    if args.clear_prior_year_agi:
        cfg.prior_year_agi = None
    if args.prior_year_state_agi is not None:
        cfg.prior_year_state_agi = args.prior_year_state_agi
    if args.clear_prior_year_state_agi:
        cfg.prior_year_state_agi = None
    after = _tax_snapshot(cfg)
    try:
        # argparse's float takes "inf" and "nan".
        config_store.validate_tax_amounts(after)
    except ValueError as exc:
        return _print_error(str(exc))
    if before == after:
        _print_state("noop", f"tax_year={cfg.tax_year}")
        return 0
    config_store.save_tax(ctx.db_path, cfg, replace_collections=False)
    _print_state("updated", f"tax_year={cfg.tax_year}")
    return 0


def _tax_snapshot(cfg) -> dict:
    return {
        "filing_status": cfg.filing_status,
        "tax_year": cfg.tax_year,
        "state": cfg.state,
        "you": config_store.earner_inputs_dict(cfg.you, "you"),
        "spouse": config_store.earner_inputs_dict(cfg.spouse, "spouse"),
        "federal_estimated_paid": cfg.federal_estimated_paid,
        "state_estimated_paid": cfg.state_estimated_paid,
        "enable_qbi_deduction": cfg.enable_qbi_deduction,
        "prior_year_federal_tax": cfg.prior_year_federal_tax,
        "prior_year_state_tax": cfg.prior_year_state_tax,
        "prior_year_agi": cfg.prior_year_agi,
        "prior_year_state_agi": cfg.prior_year_state_agi,
    }


def _tax_rates_dispatch(args, istota_config) -> int:
    ra = args.rates_action
    ctx = _load_user_ctx(istota_config, args.user)
    if ra == "list":
        for row in config_store.list_tax_year_rates(ctx.db_path):
            print(json.dumps(row, indent=2, ensure_ascii=False))
        return 0
    if ra == "remove":
        ok = config_store.delete_tax_year_rates(ctx.db_path, args.year)
        _print_state("noop" if not ok else "removed", f"year_rates year={args.year}")
        return 0
    # set
    # Payroll scalars only. Brackets and standard deductions moved to
    # `tax schedule`, which carries the filing-status dimension they have.
    fields: dict[str, Any] = {}
    for k in ("ss_wage_base", "ss_rate", "medicare_rate", "se_taxable_fraction"):
        v = getattr(args, k, None)
        if v is not None:
            fields[k] = v
    state = config_store.upsert_tax_year_rates(ctx.db_path, args.year, **fields)
    _print_state(state, f"year_rates year={args.year}")
    return 0


def _tax_pattern_dispatch(args, istota_config) -> int:
    pa = args.pattern_action
    ctx = _load_user_ctx(istota_config, args.user)
    if pa == "list":
        patterns = config_store.list_tax_patterns(ctx.db_path)
        for kind in ("se_income", "se_expense"):
            for p in patterns.get(kind, []):
                print(f"{kind:12} {p}")
        return 0
    if pa == "add":
        state = config_store.add_tax_pattern(ctx.db_path, args.kind, args.pattern)
        _print_state(state, f"pattern kind={args.kind} pattern={args.pattern}")
        return 0
    if pa == "remove":
        ok = config_store.remove_tax_pattern(ctx.db_path, args.kind, args.pattern)
        _print_state("noop" if not ok else "removed",
                     f"pattern kind={args.kind} pattern={args.pattern}")
        return 0
    return _print_error(f"unknown pattern action: {pa}")


# =============================================================================
# Monarch
# =============================================================================


def _add_monarch(sub) -> None:
    p = sub.add_parser("monarch", help="Manage monarch sync config")
    s = p.add_subparsers(dest="monarch_action", required=True)

    prof = s.add_parser("profile", help="Manage profiles")
    ps = prof.add_subparsers(dest="profile_action", required=True)
    for action in ("add", "update"):
        a = ps.add_parser(action)
        a.add_argument("--user", "-u", required=True)
        a.add_argument("--name", required=True)
        a.add_argument("--ledger")
        a.add_argument("--lookback-days", type=int)
        a.add_argument("--default-account")
        a.add_argument("--recategorize-account")
    prm = ps.add_parser("remove")
    prm.add_argument("--user", "-u", required=True)
    prm.add_argument("--name", required=True)
    pls = ps.add_parser("list")
    pls.add_argument("--user", "-u", required=True)

    am = s.add_parser("account-map", help="Manage profile/global account mappings")
    ams = am.add_subparsers(dest="account_map_action", required=True)
    amset = ams.add_parser("set")
    _add_profile_or_global(amset)
    amset.add_argument("--monarch-name", required=True)
    amset.add_argument("--account", required=True)
    amunset = ams.add_parser("unset")
    _add_profile_or_global(amunset)
    amunset.add_argument("--monarch-name", required=True)
    amlist = ams.add_parser("list")
    _add_profile_or_global(amlist)

    cm = s.add_parser("category-map", help="Manage profile/global category mappings")
    cms = cm.add_subparsers(dest="category_map_action", required=True)
    cmset = cms.add_parser("set")
    _add_profile_or_global(cmset)
    cmset.add_argument("--category", required=True)
    cmset.add_argument("--account", required=True)
    cmunset = cms.add_parser("unset")
    _add_profile_or_global(cmunset)
    cmunset.add_argument("--category", required=True)
    cmlist = cms.add_parser("list")
    _add_profile_or_global(cmlist)

    tf = s.add_parser("tag-filter", help="Manage tag filters")
    tfs = tf.add_subparsers(dest="tag_filter_action", required=True)
    tfadd = tfs.add_parser("add")
    _add_profile_or_global(tfadd)
    tfadd.add_argument("--kind", choices=("include", "exclude"), required=True)
    tfadd.add_argument("--tag", required=True)
    tfrm = tfs.add_parser("remove")
    _add_profile_or_global(tfrm)
    tfrm.add_argument("--kind", choices=("include", "exclude"), required=True)
    tfrm.add_argument("--tag", required=True)
    tflist = tfs.add_parser("list")
    _add_profile_or_global(tflist)

    sw = s.add_parser(
        "switch-to-store",
        help="Feed Monarch into the transaction store instead of the profiles; one way",
    )
    sw.add_argument("--user", "-u", required=True)
    sw.add_argument("--cutover", help="The date the business ledgers book from; default today")
    sw.add_argument("--household", help="The ledger that takes every transaction")
    sw.add_argument("--dry-run", action="store_true",
                    help="Print the plan and every failed check, writing nothing")

    bf = s.add_parser(
        "backfill", help="Fetch Monarch's history into the store, month by month",
    )
    bf.add_argument("--user", "-u", required=True)
    bf.add_argument("--since", required=True, help="The first date to fetch")
    bf.add_argument("--until", help="The last date to fetch; default today")


def _add_profile_or_global(p: argparse.ArgumentParser) -> None:
    p.add_argument("--user", "-u", required=True)
    grp = p.add_mutually_exclusive_group(required=True)
    grp.add_argument("--profile")
    grp.add_argument("--global", dest="global_scope", action="store_true")


def _resolve_profile_arg(args) -> str | None:
    if getattr(args, "global_scope", False):
        return None
    return args.profile


def _monarch_dispatch(args, istota_config) -> int:
    a = args.monarch_action
    if a == "profile":
        return _monarch_profile_dispatch(args, istota_config)
    if a == "account-map":
        return _monarch_account_map_dispatch(args, istota_config)
    if a == "category-map":
        return _monarch_category_map_dispatch(args, istota_config)
    if a == "tag-filter":
        return _monarch_tag_filter_dispatch(args, istota_config)
    if a == "switch-to-store":
        return _monarch_switch(args, istota_config)
    if a == "backfill":
        return _monarch_backfill(args, istota_config)
    return _print_error(f"unknown monarch action: {a}")


def _monarch_ctx(istota_config, user_id: str):
    """What `monarch_intake` takes: the user's paths, ledgers and Monarch secrets."""
    from types import SimpleNamespace

    from istota.money import load_user_secrets

    user_ctx = _load_user_ctx(istota_config, user_id)
    try:
        secrets = load_user_secrets(user_id, istota_config) or None
    except Exception:  # noqa: BLE001 - the fetch then says what is missing
        secrets = None
    return SimpleNamespace(
        db_path=user_ctx.db_path, ledgers=list(user_ctx.ledgers), secrets=secrets,
        framework_config=istota_config, active_user=user_id,
    )


def _monarch_switch(args, istota_config) -> int:
    from istota.money import _loader, monarch_intake

    ctx = _monarch_ctx(istota_config, args.user)
    try:
        result = monarch_intake.switch_to_store(
            ctx, cutover=args.cutover, dry_run=args.dry_run, household=args.household,
            today=_loader.user_today(args.user, istota_config),
        )
    except config_store.SwitchRefused as exc:
        print("error: the switch was refused:", file=sys.stderr)
        for problem in exc.problems:
            print(f"  {problem['precondition']}: {problem['message']}", file=sys.stderr)
        return 2
    except monarch_intake.MonarchFetchFailed as exc:
        return _print_error(str(exc))
    if args.dry_run:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    resync = result["resync"]
    counts = (
        f" appended={resync['appended']} removed={resync['removed']} "
        f"flagged={resync['flagged']} held={resync['held']} excluded={resync['excluded']}"
        if resync is not None else ""
    )
    _print_state(
        "updated",
        f"monarch intake_mode=store cutover={result['cutover']} "
        f"household={result['household']}{counts}",
    )
    for ledger, errors in (resync or {}).get("failed", {}).items():
        print(f"warning: {ledger} refused its entries: {'; '.join(errors)}", file=sys.stderr)
    if result["status"] == "partial":
        if result.get("error"):
            print(f"warning: booking the stored transactions failed: {result['error']}",
                  file=sys.stderr)
        print("warning: the switch is done; the next Monarch sync books the stored "
              "transactions again under the new routes", file=sys.stderr)
        return 1
    return 0


def _monarch_backfill(args, istota_config) -> int:
    from istota.money import _loader, monarch_intake

    ctx = _monarch_ctx(istota_config, args.user)
    result = monarch_intake.backfill(
        ctx, since=args.since, until=args.until,
        today=_loader.user_today(args.user, istota_config),
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if result["status"] != "ok":
        return _print_error(result.get("error") or "the backfill stopped")
    return 0


def _monarch_profile_dispatch(args, istota_config) -> int:
    pa = args.profile_action
    ctx = _load_user_ctx(istota_config, args.user)
    if pa == "remove":
        ok = config_store.delete_monarch_profile(ctx.db_path, args.name)
        _print_state("noop" if not ok else "removed", f"profile name={args.name}")
        return 0
    if pa == "list":
        for row in config_store.list_monarch_profiles(ctx.db_path):
            print(json.dumps(row, indent=2, ensure_ascii=False))
        return 0
    fields: dict[str, Any] = {}
    for k in ("ledger", "lookback_days", "default_account", "recategorize_account"):
        v = getattr(args, k, None)
        if v is not None:
            fields[k] = v
    _, state = config_store.upsert_monarch_profile(ctx.db_path, args.name, **fields)
    _print_state(state, f"profile name={args.name}")
    return 0


def _monarch_account_map_dispatch(args, istota_config) -> int:
    a = args.account_map_action
    ctx = _load_user_ctx(istota_config, args.user)
    profile = _resolve_profile_arg(args)
    scope = profile or "__global__"
    if a == "set":
        state = config_store.set_account_map_entry(
            ctx.db_path, profile, args.monarch_name, args.account,
        )
        _print_state(state, f"account_map profile={scope} {args.monarch_name}={args.account}")
        return 0
    if a == "unset":
        ok = config_store.unset_account_map_entry(
            ctx.db_path, profile, args.monarch_name,
        )
        _print_state("noop" if not ok else "removed",
                     f"account_map profile={scope} {args.monarch_name}")
        return 0
    if a == "list":
        for k, v in config_store.get_account_map(ctx.db_path, profile).items():
            print(f"{k}\t{v}")
        return 0
    return _print_error(f"unknown account-map action: {a}")


def _monarch_category_map_dispatch(args, istota_config) -> int:
    a = args.category_map_action
    ctx = _load_user_ctx(istota_config, args.user)
    profile = _resolve_profile_arg(args)
    scope = profile or "__global__"
    if a == "set":
        state = config_store.set_category_map_entry(
            ctx.db_path, profile, args.category, args.account,
        )
        _print_state(state, f"category_map profile={scope} {args.category}={args.account}")
        return 0
    if a == "unset":
        ok = config_store.unset_category_map_entry(
            ctx.db_path, profile, args.category,
        )
        _print_state("noop" if not ok else "removed",
                     f"category_map profile={scope} {args.category}")
        return 0
    if a == "list":
        for k, v in config_store.get_category_map(ctx.db_path, profile).items():
            print(f"{k}\t{v}")
        return 0
    return _print_error(f"unknown category-map action: {a}")


def _monarch_tag_filter_dispatch(args, istota_config) -> int:
    a = args.tag_filter_action
    ctx = _load_user_ctx(istota_config, args.user)
    profile = _resolve_profile_arg(args)
    scope = profile or "__global__"
    if a == "add":
        state = config_store.add_tag_filter(
            ctx.db_path, profile, args.kind, args.tag,
        )
        _print_state(state, f"tag_filter profile={scope} kind={args.kind} tag={args.tag}")
        return 0
    if a == "remove":
        ok = config_store.remove_tag_filter(
            ctx.db_path, profile, args.kind, args.tag,
        )
        _print_state("noop" if not ok else "removed",
                     f"tag_filter profile={scope} kind={args.kind} tag={args.tag}")
        return 0
    if a == "list":
        tf = config_store.get_tag_filters(ctx.db_path, profile)
        for tag in tf["include"]:
            print(f"include\t{tag}")
        for tag in tf["exclude"]:
            print(f"exclude\t{tag}")
        return 0
    return _print_error(f"unknown tag-filter action: {a}")


# =============================================================================
# Transaction rules -- `istota money rules ...`
#
# A top-level group rather than a verb under `monarch`: a rule is matched
# against the `NormalizedTransaction` every importer produces. The three
# `monarch account-map|category-map|tag-filter` groups stay, serving the dict
# views over the same table.
#
# The third front end over `config_store`'s rule accessors, after the HTTP
# routes and the web section, and the twin of the skill's `transaction-rules`.
# `add` and `update` take the `--when` / `--then` grammar of
# `money/rule_clauses.py`, which both surfaces share. What every surface owes
# the others is the same validation, which it gets by calling the same
# accessors, and no *error or state* message carrying a condition value, a
# payee or an account: they are the user's financial data and this stdout
# reaches an Ansible log. `list` and `test` do print them, and are meant to.
# =============================================================================


def _add_rules(sub) -> None:
    p = sub.add_parser("rules", help="Manage transaction rules")
    s = p.add_subparsers(dest="rules_action", required=True)

    ls = s.add_parser("list", help="Rules in evaluation order")
    ls.add_argument("--user", "-u", required=True)
    ls.add_argument("--source", help="Only this source, e.g. monarch-api; '' is any-source")
    ls.add_argument("--origin", choices=("user", "migrated", "seed"))
    ls.add_argument("--search", help="Match names, condition values and action targets")
    ls.add_argument(
        "--enabled-only", action="store_true",
        help="Drop the switched-off rules an import already ignores",
    )

    add = s.add_parser("add", help="Write one rule")
    add.add_argument("--user", "-u", required=True)
    # Required, for the reason `routes._explicit_scope` gives: `''` is "any
    # source", so an omitted flag would be the widest scope arrived at by
    # saying nothing. `''` stays legal; it just has to be typed.
    add.add_argument("--source", required=True,
                     help="Importer name, e.g. monarch-api; '' is any source")
    rule_clauses.add_clause_arguments(add)
    add.add_argument("--disabled", action="store_true", help="Store the rule switched off")

    up = s.add_parser(
        "update",
        help="Change one rule: --when replaces every condition, --then every action",
    )
    up.add_argument("--user", "-u", required=True)
    up.add_argument("--id", type=int, required=True, dest="rule_id")
    up.add_argument("--source", help="Importer name; '' is any source")
    rule_clauses.add_clause_arguments(up)
    grp = up.add_mutually_exclusive_group()
    grp.add_argument("--enable", dest="enabled", action="store_true", default=None)
    grp.add_argument("--disable", dest="enabled", action="store_false", default=None)

    rm = s.add_parser("remove", help="Delete one rule")
    rm.add_argument("--user", "-u", required=True)
    rm.add_argument("--id", type=int, required=True, dest="rule_id")

    test = s.add_parser(
        "test", help="Classify and book a made-up transaction against the stored rules",
    )
    test.add_argument("--user", "-u", required=True)
    test.add_argument("--ledger", required=True, help="The ledger the run would book into")
    test.add_argument("--source", required=True,
                      help="The importer the run would be, e.g. monarch-api")
    rule_clauses.add_test_arguments(test)

    pv = s.add_parser(
        "preview", help="How many stored rows these conditions match, with a page of them",
    )
    pv.add_argument("--user", "-u", required=True)
    pv.add_argument("--source", required=True,
                    help="Importer name, e.g. monarch-api; '' is any source")
    rule_clauses.add_preview_arguments(pv)

    cov = s.add_parser(
        "coverage", help="The source values recent imports carried, and what each posted to",
    )
    cov.add_argument("--user", "-u", required=True)
    cov.add_argument("--field", choices=COVERAGE_FIELDS, default="category")
    cov.add_argument("--limit", type=int, default=500)
    cov.add_argument("--profile", help="One Monarch profile's rows; '' the profile-less ones")


def _rule_changes(args, *, creating: bool) -> dict[str, Any]:
    """The scalar rule fields this argv names, and only those."""
    changes: dict[str, Any] = {}
    for key in ("source", "name", "priority", "note", "hint"):
        value = getattr(args, key, None)
        if value is not None:
            changes[key] = value
    if creating:
        changes["enabled"] = not args.disabled
    elif args.enabled is not None:
        changes["enabled"] = args.enabled
    return changes


def _rules_dispatch(args, istota_config) -> int:
    a = args.rules_action
    ctx = _load_user_ctx(istota_config, args.user)

    if a == "list":
        for row in config_store.list_transaction_rules(
            ctx.db_path, source=args.source, q=args.search or None,
            origin=args.origin, include_disabled=not args.enabled_only,
        ):
            print(json.dumps(row, indent=2, ensure_ascii=False))
        return 0

    if a in ("add", "update"):
        creating = a == "add"
        rule = rule_clauses.write_rule(
            ctx.db_path, None if creating else args.rule_id,
            when=args.when, then=args.then,
            changes=_rule_changes(args, creating=creating),
        )
        if rule is None:
            return _print_error(f"no rule with id {args.rule_id}")
        _print_state("created" if creating else "updated", rule_clauses.rule_summary(rule))
        return 0

    if a == "remove":
        removed = config_store.delete_transaction_rule(ctx.db_path, args.rule_id)
        _print_state("removed" if removed else "noop", f"rule id={args.rule_id}")
        return 0

    if a == "test":
        from istota.money.core.transactions import run_rule_test

        txn = rule_engine.rule_test_transaction(rule_clauses.rule_test_fields(args))
        report = run_rule_test(
            ctx.db_path, txn, ledger=args.ledger, source=args.source, ledgers=ctx.ledgers or (),
        )
        print(json.dumps({"status": "ok", **report}, indent=2, ensure_ascii=False))
        return 0

    if a == "preview":
        answer = rule_clauses.preview_rule(
            ctx.db_path, source=args.source, when=args.when,
            limit=args.limit, offset=args.offset, since=args.since, ledgers=ctx.ledgers,
        )
        print(json.dumps({"status": "ok", **answer}, indent=2, ensure_ascii=False))
        return 0

    if a == "coverage":
        from istota.money.core.transactions import rule_coverage

        answer = rule_coverage(
            ctx.db_path, field=args.field, limit=args.limit, profile=args.profile,
        )
        print(json.dumps({"status": "ok", **answer}, indent=2, ensure_ascii=False))
        return 0

    return _print_error(f"unknown rules action: {a}")


# =============================================================================
# Categories and tags -- `istota money categories|tags ...`
#
# What a rule classifies into, and the labels it writes onto an entry. The
# store validates; these verbs only translate flags. State lines name ids and
# tag names, never an account.
# =============================================================================


def _add_categories(sub) -> None:
    p = sub.add_parser("categories", help="Manage transaction categories")
    s = p.add_subparsers(dest="categories_action", required=True)

    ls = s.add_parser("list", help="Every category, grouped")
    ls.add_argument("--user", "-u", required=True)
    ls.add_argument("--active-only", action="store_true", help="Leave out archived ones")

    add = s.add_parser("add", help="Create a category")
    add.add_argument("--user", "-u", required=True)
    add.add_argument("--name", required=True)
    add.add_argument("--group", default="", help="The group above it; empty for none")
    add.add_argument("--kind", required=True, choices=category_model.KINDS)
    add.add_argument(
        "--account",
        help="Default account; omitted, Expenses:GROUP:NAME or Income:GROUP:NAME "
             "is suggested (a transfer needs one)",
    )
    add.add_argument("--note")
    _add_ledger_account_flag(add)

    up = s.add_parser("update", help="Change a category; unnamed fields are kept")
    up.add_argument("--user", "-u", required=True)
    up.add_argument("--id", type=int, required=True, dest="category_id")
    up.add_argument("--name")
    up.add_argument("--group")
    up.add_argument("--kind", choices=category_model.KINDS)
    up.add_argument("--account", help="New bookings only; booked entries are not moved")
    up.add_argument("--note")
    _add_ledger_account_flag(up)
    up.add_argument("--clear-ledger-account", action="append", default=[],
                    metavar="LEDGER", help="Drop one ledger's account, repeatable")

    ar = s.add_parser("archive", help="Hide a category from pickers; rules keep it")
    ar.add_argument("--user", "-u", required=True)
    ar.add_argument("--id", type=int, required=True, dest="category_id")
    ar.add_argument("--undo", action="store_true", help="Unarchive it")

    rm = s.add_parser("delete", help="Delete a category no rule uses")
    rm.add_argument("--user", "-u", required=True)
    rm.add_argument("--id", type=int, required=True, dest="category_id")

    imp = s.add_parser("import-accounts", help="One category per account open in a ledger")
    imp.add_argument("--user", "-u", required=True)
    imp.add_argument("--ledger", required=True)
    imp.add_argument("--account", action="append", required=True, dest="accounts",
                     help="An account open in that ledger, repeatable")

    conv = s.add_parser(
        "convert-monarch",
        help="Turn the Monarch category map rules into categories with an account "
             "per ledger; with no flag, print the proposal",
    )
    conv.add_argument("--user", "-u", required=True)
    mode = conv.add_mutually_exclusive_group()
    mode.add_argument("--check", metavar="PLAN.json",
                      help="Run the checks over an edited proposal, writing nothing")
    mode.add_argument("--apply", metavar="PLAN.json",
                      help="Check an edited proposal and apply it")
    mode.add_argument("--revert", action="store_true",
                      help="Put back every rule the conversion rewrote")


def _add_ledger_account_flag(p: argparse.ArgumentParser) -> None:
    p.add_argument("--ledger-account", action="append", default=[],
                   metavar="LEDGER=ACCOUNT",
                   help="The account this category books to in one ledger, repeatable")


def _categories_dispatch(args, istota_config) -> int:
    a = args.categories_action
    ctx = _load_user_ctx(istota_config, args.user)

    if a == "list":
        for row in config_store.list_categories(
            ctx.db_path, include_archived=not args.active_only,
        ):
            print(json.dumps(row, indent=2, ensure_ascii=False))
        return 0

    if a == "add":
        fields: dict[str, Any] = {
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
        row = config_store.create_category(ctx.db_path, **fields)
        _print_state("created", f"category id={row['id']}")
        return 0

    if a == "update":
        current = config_store.get_category(ctx.db_path, args.category_id)
        if current is None:
            return _print_error(f"no category with id {args.category_id}")
        fields = {}
        for flag, key in (("name", "name"), ("group", "group_name"), ("kind", "kind"),
                          ("account", "account"), ("note", "note")):
            value = getattr(args, flag)
            if value is not None:
                fields[key] = value
        if args.ledger_account or args.clear_ledger_account:
            fields["ledger_accounts"] = category_model.changed_ledger_accounts(
                current["ledger_accounts"], args.ledger_account, args.clear_ledger_account,
            )
        row = config_store.update_category(ctx.db_path, args.category_id, **fields)
        if row is None:
            return _print_error(f"no category with id {args.category_id}")
        _print_state("updated", f"category id={row['id']}")
        return 0

    if a == "archive":
        row = config_store.archive_category(
            ctx.db_path, args.category_id, archived=not args.undo,
        )
        if row is None:
            return _print_error(f"no category with id {args.category_id}")
        _print_state("unarchived" if args.undo else "archived", f"category id={row['id']}")
        return 0

    if a == "delete":
        try:
            removed = config_store.delete_category(ctx.db_path, args.category_id)
        except config_store.InUseError as exc:
            return _print_in_use(exc)
        _print_state("removed" if removed else "noop", f"category id={args.category_id}")
        return 0

    if a == "import-accounts":
        try:
            created, skipped = config_store.import_categories_from_ledger(
                ctx.db_path, ctx.ledgers or [], args.ledger, args.accounts,
            )
        except (config_store.LedgerNotFoundError, config_store.LedgerUnreadableError) as exc:
            return _print_error(str(exc))
        _print_state(
            "created" if created else "noop",
            f"{len(created)} categories, skipped {len(skipped)}",
        )
        for row in skipped:
            print(json.dumps(row, ensure_ascii=False))
        return 0

    if a == "convert-monarch":
        return _convert_monarch(ctx, args)

    return _print_error(f"unknown categories action: {a}")


def _read_plan(path: str) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"cannot read the plan: {exc.strerror or exc}") from None
    except json.JSONDecodeError as exc:
        raise ValueError(f"the plan is not JSON: line {exc.lineno}") from None


def _convert_monarch(ctx, args) -> int:
    if args.revert:
        result = config_store.revert_monarch_category_conversion(ctx.db_path)
        _print_state("updated", f"restored {result['restored']} rules")
        return 0
    if not (args.check or args.apply):
        proposal = config_store.convert_monarch_category_rules(ctx.db_path)
        print(json.dumps(proposal, indent=2, ensure_ascii=False))
        return 0
    plan = _read_plan(args.check or args.apply)
    try:
        result = config_store.convert_monarch_category_rules(
            ctx.db_path, plan=plan, apply=bool(args.apply),
        )
    except config_store.ConversionRefused as exc:
        print("error: the conversion would change how Monarch rows book:", file=sys.stderr)
        for case in exc.cases:
            print(f"  {config_store._case_line(case)}", file=sys.stderr)
        return 2
    if args.check:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    _print_state(
        "updated",
        f"converted {result['converted']} rules, created "
        f"{len(result['categories_created'])} categories, re-pointed "
        f"{result['fidelity_repointed']} Fidelity rules",
    )
    return 0


def _add_tags(sub) -> None:
    p = sub.add_parser("tags", help="Manage the tags rules write onto entries")
    s = p.add_subparsers(dest="tags_action", required=True)

    ls = s.add_parser("list", help="Every tag")
    ls.add_argument("--user", "-u", required=True)
    ls.add_argument("--active-only", action="store_true", help="Leave out archived ones")

    add = s.add_parser("add", help="Create a tag")
    add.add_argument("--user", "-u", required=True)
    add.add_argument("--name", required=True, help="Stored lowercased")
    add.add_argument("--color", choices=category_model.TAG_COLORS)
    add.add_argument("--description", help="Shown in the tag picker")

    up = s.add_parser("update", help="Change a tag; unnamed fields are kept")
    up.add_argument("--user", "-u", required=True)
    up.add_argument("--name", required=True, help="The tag to change")
    up.add_argument(
        "--rename",
        help="A new name; the rules, routes and booked entries that carry the tag follow it",
    )
    up.add_argument("--color", choices=category_model.TAG_COLORS)
    up.add_argument("--description")

    ar = s.add_parser("archive", help="Hide a tag from pickers; rules keep it")
    ar.add_argument("--user", "-u", required=True)
    ar.add_argument("--name", required=True)
    ar.add_argument("--undo", action="store_true", help="Unarchive it")

    rm = s.add_parser("remove", help="Delete a tag no rule adds")
    rm.add_argument("--user", "-u", required=True)
    rm.add_argument("--name", required=True)


def _tags_dispatch(args, istota_config) -> int:
    a = args.tags_action
    ctx = _load_user_ctx(istota_config, args.user)

    if a == "list":
        for row in config_store.list_tags(
            ctx.db_path, include_archived=not args.active_only,
        ):
            print(json.dumps(row, indent=2, ensure_ascii=False))
        return 0

    if a == "add":
        fields = {"name": args.name}
        if args.color is not None:
            fields["color"] = args.color
        if args.description is not None:
            fields["description"] = args.description
        row = config_store.create_tag(ctx.db_path, **fields)
        _print_state("created", f"tag name={row['name']}")
        return 0

    if a in ("update", "archive"):
        tag = config_store.get_tag_by_name(ctx.db_path, args.name)
        if tag is None:
            return _print_error(f"no tag named {args.name}")
        if a == "archive":
            fields: dict[str, Any] = {"archived": not args.undo}
            state = "unarchived" if args.undo else "archived"
        else:
            named = {"name": args.rename, "color": args.color, "description": args.description}
            fields = {key: value for key, value in named.items() if value is not None}
            if not fields:
                return _print_error("name at least one field to change")
            state = "updated"
        from istota.money import intake_ops

        answer = intake_ops.update_tag(ctx, tag["id"], **fields)
        row = answer["tag"]
        if row is None:
            return _print_error(f"no tag named {args.name}")
        _print_state(state, f"tag name={row['name']}")
        if answer["booking"] is not None:
            print(json.dumps(answer["booking"], indent=2, ensure_ascii=False))
        entries = answer["entries"]
        if entries is not None:
            print(json.dumps({"entries": entries}, indent=2, ensure_ascii=False))
            stale = [row for row in entries["left"] if row["entry"]]
            unchecked = sorted({row["ledger"] for row in entries["left"] if not row["entry"]})
            if stale:
                return _print_error(f"{len(stale)} ledger entries still carry the old name")
            if unchecked:
                return _print_error(f"could not check ledgers: {', '.join(unchecked)}")
        return 0

    if a == "remove":
        name = category_model.validate_tag_name(args.name)
        tag = config_store.get_tag_by_name(ctx.db_path, name)
        if tag is None:
            _print_state("noop", f"tag name={name}")
            return 0
        try:
            config_store.delete_tag(ctx.db_path, tag["id"])
        except config_store.InUseError as exc:
            return _print_in_use(exc)
        _print_state("removed", f"tag name={name}")
        return 0

    return _print_error(f"unknown tags action: {a}")


def _add_ledgers(sub) -> None:
    p = sub.add_parser("ledgers", help="List, create, order and archive ledgers")
    s = p.add_subparsers(dest="ledgers_action", required=True)

    ls = s.add_parser("list", help="Every ledger in order, archived ones last")
    ls.add_argument("--user", "-u", required=True)

    add = s.add_parser("add", help="Create a ledger file")
    add.add_argument("--user", "-u", required=True)
    add.add_argument("--name", required=True, help="Stored lowercased; the file name")
    add.add_argument("--title", help="option \"title\" (default: the name)")
    add.add_argument("--currency", help="option \"operating_currency\" (default USD)")
    add.add_argument(
        "--starter", action="store_true", help="Start from the starter chart of accounts",
    )

    order = s.add_parser("order", help="Set the order; the first is the default")
    order.add_argument("--user", "-u", required=True)
    order.add_argument("ledgers", nargs="+", help="Every unarchived ledger, once each")

    for verb, text in (("archive", "Archive a ledger"), ("unarchive", "Unarchive a ledger")):
        arc = s.add_parser(verb, help=text)
        arc.add_argument("--user", "-u", required=True)
        arc.add_argument("--name", required=True)

    tax = s.add_parser("tax", help="Set the ledger tax calculations read SE income from")
    tax.add_argument("--user", "-u", required=True)
    which = tax.add_mutually_exclusive_group(required=True)
    which.add_argument("--name", help="The ledger; it moves from any other")
    which.add_argument("--clear", action="store_true", help="No ledger is the tax ledger")

    transfers = s.add_parser(
        "transfers", help="Set whether a ledger's Transactions page lists transfers",
    )
    transfers.add_argument("--user", "-u", required=True)
    transfers.add_argument("--name", required=True)
    shown = transfers.add_mutually_exclusive_group(required=True)
    shown.add_argument(
        "--show", action="store_true",
        help="List entries that move money between accounts, with income and expenses",
    )
    shown.add_argument("--hide", action="store_true", help="List income and expenses only")


def _ledgers_dispatch(args, istota_config) -> int:
    from istota.money import ledger_files

    a = args.ledgers_action
    ctx = _load_user_ctx(istota_config, args.user)
    known = [
        entry["name"].lower()
        for entry in config_store.order_ledgers(ctx.db_path, ctx.ledgers)
    ]

    if a == "list":
        for row in config_store.ledgers_view(ctx.db_path, ctx.ledgers):
            print(json.dumps(row, indent=2, ensure_ascii=False))
        return 0

    if a == "add":
        try:
            path = ledger_files.create_ledger(
                ctx, args.name, title=args.title, currency=args.currency,
                starter=args.starter,
            )
        except ledger_files.LedgerCheckError as exc:
            return _print_error("; ".join([str(exc), *exc.errors]))
        except OSError as exc:
            return _print_error(str(exc))
        config_store.place_new_ledger(ctx.db_path, path.stem, known_ledgers=known)
        _print_state("created", f"ledger name={path.stem}")
        return 0

    if a == "order":
        order = config_store.set_ledger_order(ctx.db_path, args.ledgers, known_ledgers=known)
        _print_state("updated", "ledger order=" + ",".join(order))
        return 0

    if a in ("archive", "unarchive"):
        action = config_store.archive_ledger if a == "archive" else config_store.unarchive_ledger
        try:
            row = action(ctx.db_path, args.name, known_ledgers=known)
        except config_store.UnknownLedgerError as exc:
            return _print_error(str(exc))
        _print_state(f"{a}d", f"ledger name={row['ledger']}")
        return 0

    if a == "tax":
        try:
            current = config_store.set_tax_ledger(
                ctx.db_path, None if args.clear else args.name, known_ledgers=known,
            )
        except config_store.UnknownLedgerError as exc:
            return _print_error(str(exc))
        except ValueError as exc:
            return _print_error(str(exc))
        _print_state("updated", f"tax_ledger={current or '(none)'}")
        return 0

    if a == "transfers":
        try:
            shown = config_store.set_show_transfers(
                ctx.db_path, args.name, args.show, known_ledgers=known,
            )
        except config_store.UnknownLedgerError as exc:
            return _print_error(str(exc))
        state = "on" if shown else "off"
        _print_state("updated", f"ledger name={args.name.strip().lower()} show_transfers={state}")
        return 0

    return _print_error(f"unknown ledgers action: {a}")


# =============================================================================
# `istota money import-file`, `review`, `import-accounts`, `ledger-routes`
#
# The transaction import goes through `istota.money.intake_ops`, the module
# the web routes and the skill call, so the three surfaces cannot drift.
# =============================================================================


def _add_import_file(sub) -> None:
    p = sub.add_parser(
        "import-file",
        help="Import a standard CSV, a Fidelity Full View export, an OFX or QFX statement, or "
             "a CSV whose layout is saved, through the transaction store",
    )
    p.add_argument("--user", "-u", required=True)
    p.add_argument("path", help="The exported statement file")
    p.add_argument("--source", help="Importer name (detected from the header when absent)")
    p.add_argument(
        "--account",
        help="The account a converted statement (OFX, saved layout) is for; needed when the "
             "file names none",
    )
    p.add_argument("--dry-run", action="store_true", help="Print the preview, write nothing")
    p.add_argument(
        "--map", action="append", default=[], metavar="ACCOUNT=Assets:...",
        help="Map a source account to its account in the ledger that takes everything "
             "(repeatable); applied on commit",
    )
    p.add_argument("--yes", action="store_true", help="Commit; without it nothing is imported")


def _import_file_dispatch(args, istota_config) -> int:
    from istota.money import intake_ops
    from istota.money.core import intake

    ctx = _load_user_ctx(istota_config, args.user)
    mappings = intake_ops.household_mappings(ctx, args.map)
    try:
        staged = intake_ops.import_file(
            ctx, args.path, source=args.source, filename=Path(args.path).name,
            account=args.account, framework_config=istota_config, user_id=args.user,
        )
    except intake_ops.AccountRequired as exc:
        hint = f" (suggested: {exc.account_hint})" if exc.account_hint else ""
        return _print_error(f"{exc}{hint}")
    except (intake.StagingError, ValueError) as exc:
        return _print_error(str(exc))
    batch_id = staged["batch_id"]
    summary = intake_ops.preview_summary(staged["preview"])
    if "conversion" in staged:
        summary["conversion_checks"] = staged["conversion"]["checks"]
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    if args.dry_run or not args.yes:
        intake_ops.discard(ctx, batch_id)
        _print_state("noop", f"import batch={batch_id} previewed; re-run with --yes to import")
        return 0
    try:
        answer = intake_ops.commit(
            ctx, batch_id, framework_config=istota_config, user_id=args.user,
            account_mappings=mappings,
        )
    except intake.UnmappedAccountsError as exc:
        intake_ops.discard(ctx, batch_id)
        return _print_error(
            f"{exc}: " + "; ".join(exc.accounts) + " (map each with --map)"
        )
    except intake_ops.ImportBusy as exc:
        intake_ops.discard(ctx, batch_id)
        return _print_error(str(exc))
    except intake.BatchStateError as exc:
        return _print_error(str(exc))
    print(json.dumps(answer["result"], indent=2, ensure_ascii=False))
    result = answer["result"]
    _print_state(
        "created" if result["inserted"] else "noop",
        f"import batch={batch_id} inserted={result['inserted']} "
        f"already_imported={result['already_imported']} "
        f"classifier_queued={str(answer['classifier_queued']).lower()}",
    )
    return 0


def _add_review(sub) -> None:
    from istota.money.core import intake

    p = sub.add_parser("review", help="Imported transactions waiting for review")
    s = p.add_subparsers(dest="review_action", required=True)

    ls = s.add_parser("list", help="Imported rows, newest first")
    ls.add_argument("--user", "-u", required=True)
    ls.add_argument(
        "--flag", choices=("any", *intake.REVIEW_FLAGS), default="any",
        help="One review flag, or any (the default)",
    )
    ls.add_argument("--batch", type=int, help="Only this import batch")
    ls.add_argument("--limit", type=int, default=100)

    acc = s.add_parser("accept", help="Confirm rows as classified, releasing held bookings")
    acc.add_argument("--user", "-u", required=True)
    acc.add_argument("ids", nargs="+", type=int)


def _review_dispatch(args, istota_config) -> int:
    from istota.money import intake_ops
    from istota.money.core import intake

    ctx = _load_user_ctx(istota_config, args.user)
    if args.review_action == "list":
        answer = intake_ops.list_imported(
            ctx, flag=args.flag, batch_id=args.batch, limit=args.limit,
        )
        for row in answer["transactions"]:
            print(json.dumps(row, indent=2, ensure_ascii=False))
        return 0
    if args.review_action == "accept":
        try:
            answer = intake_ops.accept(ctx, args.ids)
        except intake.TransactionNotFound as exc:
            return _print_error(str(exc))
        failed = answer["booking"]["failed"]
        if failed:
            return _print_error("ledger refused: " + "; ".join(
                f"{ledger}: {', '.join(errors)}" for ledger, errors in failed.items()
            ))
        _print_state("updated", "accepted ids=" + ",".join(str(i) for i in args.ids))
        return 0
    return _print_error(f"unknown review action: {args.review_action}")


def _add_import_accounts(sub) -> None:
    p = sub.add_parser(
        "import-accounts", help="Map the accounts an export names onto ledger accounts",
    )
    s = p.add_subparsers(dest="import_accounts_action", required=True)

    ls = s.add_parser("list", help="Every import account")
    ls.add_argument("--user", "-u", required=True)
    ls.add_argument("--source", help="Only this importer")

    for verb in ("add", "update"):
        a = s.add_parser(verb, help=f"{verb.capitalize()} an import account")
        a.add_argument("--user", "-u", required=True)
        if verb == "add":
            a.add_argument("--source-account", required=True,
                           help="The account exactly as the export names it")
            a.add_argument("--source", default="fidelity-fullview-csv")
        else:
            a.add_argument("--id", type=int, required=True)
            a.add_argument("--source-account")
        a.add_argument("--label")
        a.add_argument(
            "--ledger-account", action="append", metavar="LEDGER=ACCOUNT",
            help="This account's contra account in a ledger (repeatable); "
                 "on update the list replaces the stored one",
        )
        a.add_argument("--starts-on", help="YYYY-MM-DD; rows before it are not imported")
        a.add_argument("--ends-on",
                       help="YYYY-MM-DD; rows on or after it are not imported")
        a.add_argument("--replaces", type=int, metavar="ID",
                       help="The import account this one takes over from --starts-on; "
                            "that account's --ends-on is set to the same date")
        a.add_argument("--monarch-account",
                       help="The Monarch account this replaces from --starts-on")
        a.add_argument("--currency", metavar="CODE",
                       help="A standard CSV account's one currency (ISO 4217, e.g. PLN); "
                            "'' takes each row's own, USD when a row names none")
        tags = a.add_mutually_exclusive_group()
        tags.add_argument("--tag", dest="tags", action="append", metavar="NAME",
                          help="Tag every row of this account, with a rule (repeatable); "
                               "on update the list replaces the rule's tags")
        tags.add_argument("--no-tags", dest="tags", action="store_const", const=[],
                          help="Remove the tags this account's rule adds")
        enabled = a.add_mutually_exclusive_group()
        enabled.add_argument("--enabled", dest="enabled", action="store_true", default=None)
        enabled.add_argument("--disabled", dest="enabled", action="store_false",
                             help="Don't import this account")

    rm = s.add_parser("remove", help="Delete an import account")
    rm.add_argument("--user", "-u", required=True)
    rm.add_argument("--id", type=int, required=True)


def _import_account_fields(args) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for key in ("source", "source_account", "label", "starts_on", "ends_on", "monarch_account",
                "enabled", "replaces", "tags", "currency"):
        value = getattr(args, key, None)
        if value is not None:
            fields[key] = value
    if args.ledger_account is not None:
        fields["ledgers"] = category_model.parse_ledger_account_flags(args.ledger_account)
    return fields


def _rebook_note(rebook: dict | None) -> str:
    """What saving the account did with the stored rows that waited on it."""
    if not rebook:
        return ""
    if rebook.get("status") == "skipped":
        return " waiting_rows=left_for_next_sync"
    skipped = sum((rebook.get("skipped") or {}).values())
    if not rebook.get("booked") and not skipped:
        return ""
    return f" waiting_rows_booked={rebook['booked']} waiting_rows_skipped={skipped}"


def _import_accounts_dispatch(args, istota_config) -> int:
    from istota.money import intake_ops

    a = args.import_accounts_action
    ctx = _load_user_ctx(istota_config, args.user)

    if a == "list":
        for row in config_store.list_import_accounts(ctx.db_path, source=args.source):
            print(json.dumps(row, indent=2, ensure_ascii=False))
        return 0
    if a == "add":
        answer = intake_ops.create_import_account(
            ctx, framework_config=istota_config, user_id=args.user,
            **_import_account_fields(args),
        )
        _print_state(
            "created", f"import account id={answer['import_account']['id']}"
            + _rebook_note(answer["rebook"]),
        )
        return 0
    if a == "update":
        answer = intake_ops.update_import_account(
            ctx, args.id, framework_config=istota_config, user_id=args.user,
            **_import_account_fields(args),
        )
        if answer["import_account"] is None:
            return _print_error(f"no import account with id {args.id}")
        _print_state(
            "updated", f"import account id={answer['import_account']['id']}"
            + _rebook_note(answer["rebook"]),
        )
        return 0
    if a == "remove":
        removed = config_store.delete_import_account(ctx.db_path, args.id)
        _print_state("removed" if removed else "noop", f"import account id={args.id}")
        return 0
    return _print_error(f"unknown import-accounts action: {a}")


def _add_ledger_routes(sub) -> None:
    p = sub.add_parser("ledger-routes", help="What each ledger takes from imports")
    s = p.add_subparsers(dest="ledger_routes_action", required=True)

    ls = s.add_parser("list", help="The routes, in ledger order")
    ls.add_argument("--user", "-u", required=True)

    st = s.add_parser("set", help="Set one ledger's route; the others are kept")
    st.add_argument("--user", "-u", required=True)
    st.add_argument("--ledger", required=True)
    st.add_argument("--takes", required=True, choices=("all", "tagged", "none"))
    st.add_argument("--tag", help="With --takes tagged: the tag that routes here")
    st.add_argument("--default-contra",
                    help="Contra account when an import account names none for this ledger")
    hold = st.add_mutually_exclusive_group()
    hold.add_argument("--hold-model-routing", dest="hold", action="store_true", default=None,
                      help="Hold a booking routed here by a classifier tag (the default)")
    hold.add_argument("--no-hold-model-routing", dest="hold", action="store_false")


def _ledger_routes_dispatch(args, istota_config) -> int:
    a = args.ledger_routes_action
    ctx = _load_user_ctx(istota_config, args.user)
    known = [entry["name"].lower() for entry in config_store.order_ledgers(ctx.db_path, ctx.ledgers)]

    if a == "list":
        for row in config_store.list_ledger_routes(ctx.db_path):
            print(json.dumps(row, indent=2, ensure_ascii=False))
        return 0
    if a == "set":
        ledger = args.ledger.lower()
        current = [
            {key: route[key] for key in config_store.LEDGER_ROUTE_FIELDS}
            for route in config_store.list_ledger_routes(ctx.db_path)
        ]
        previous = next((r for r in current if r["ledger"] == ledger), None)
        routes = [r for r in current if r["ledger"] != ledger]
        if args.takes != "none":
            route = {
                "ledger": ledger, "takes": args.takes,
                "tag": args.tag if args.tag is not None else (previous or {}).get("tag", ""),
                "default_contra": (
                    args.default_contra if args.default_contra is not None
                    else (previous or {}).get("default_contra", "")
                ),
                "hold_model_routing": (
                    args.hold if args.hold is not None
                    else (previous or {}).get("hold_model_routing", True)
                ),
            }
            if args.takes == "all":
                route["tag"] = ""
            routes.append(route)
        config_store.replace_ledger_routes(ctx.db_path, routes, known_ledgers=known)
        _print_state("updated", f"ledger route ledger={ledger} takes={args.takes}")
        return 0
    return _print_error(f"unknown ledger-routes action: {a}")


# =============================================================================
# Top-level dispatch table
# =============================================================================


_DISPATCH = {
    "config": _config_dispatch,
    "client": _client_dispatch,
    "company": _company_dispatch,
    "service": _service_dispatch,
    "tax": _tax_dispatch,
    "monarch": _monarch_dispatch,
    "rules": _rules_dispatch,
    "categories": _categories_dispatch,
    "tags": _tags_dispatch,
    "ledgers": _ledgers_dispatch,
    "import-file": _import_file_dispatch,
    "review": _review_dispatch,
    "import-accounts": _import_accounts_dispatch,
    "ledger-routes": _ledger_routes_dispatch,
    # Operational commands all forward to the money Click tree.
    **{name: _operational_dispatch for name in _OPERATIONAL_COMMANDS},
}
