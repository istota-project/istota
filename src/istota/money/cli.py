"""Click CLI for moneyman."""

from __future__ import annotations

import copy
import json
import logging
import sys
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

import click

from istota.experimental import requires_feature


def _output(result: dict) -> None:
    click.echo(json.dumps(result, indent=2, ensure_ascii=False))
    if result.get("status") == "error":
        sys.exit(1)


@dataclass
class UserContext:
    """Per-user configuration resolved from a [users.*] section."""
    data_dir: Path
    ledgers: list[dict] = field(default_factory=list)
    invoicing_config_path: Path | None = None
    monarch_config_path: Path | None = None
    tax_config_path: Path | None = None
    db_path: Path | None = None
    # Operator gate on the third-party ticker-metadata lookup ([money]
    # autoclass_lookup). Resolved from istota config at context-build time,
    # so both the web routes and the CLI honour one switch.
    autoclass_lookup: bool = True
    # `[money] fx_sources`, resolved the same way. Empty on a context not built
    # by `resolve_for_user`, so a hand-built one fetches no rates.
    fx_sources: tuple[str, ...] = ()
    # `{mount}/Users/{user_id}`, the one component a no-follow walk to a file
    # under `data_dir` may start from (see `money.invoice_files`). None outside
    # `resolve_for_user`, and the web invoice-file paths then refuse.
    user_root: Path | None = None

    def __post_init__(self):
        # The work store lives in this context's money.db (see work.py).
        if self.data_dir is not None and self.db_path is not None:
            from istota.money.work import bind_db_path  # noqa: PLC0415

            bind_db_path(self.data_dir, self.db_path)


class Context:
    """CLI context holding resolved configuration.

    All paths are resolved to absolute filesystem paths at config load time.
    """
    def __init__(self):
        self.data_dir: Path | None = None
        self.ledgers: list[dict] = []
        self.monarch_config_path: Path | None = None
        self.invoicing_config_path: Path | None = None
        self.tax_config_path: Path | None = None
        self.db_path: Path | None = None
        self.framework_db_path: Path | None = None
        self.framework_config = None
        self.secrets: dict | None = None
        self.api_key: str | None = None
        self.users: dict[str, UserContext] = {}
        self.active_user: str | None = None
        self.autoclass_lookup: bool = True
        self.fx_sources: tuple[str, ...] = ()
        self.user_root: Path | None = None

    @property
    def has_single_user(self) -> bool:
        return len(self.users) <= 1

    @property
    def available_users(self) -> list[str]:
        return sorted(self.users.keys())

    def activate_user(self, user_key: str) -> None:
        """Activate a user, setting data_dir/ledgers/etc from their config."""
        if user_key not in self.users:
            raise click.ClickException(f"Unknown user: {user_key}")
        uctx = self.users[user_key]
        self.active_user = user_key
        self.data_dir = uctx.data_dir
        self.ledgers = uctx.ledgers
        self.invoicing_config_path = uctx.invoicing_config_path
        self.monarch_config_path = uctx.monarch_config_path
        self.tax_config_path = uctx.tax_config_path
        self.db_path = uctx.db_path
        self.autoclass_lookup = uctx.autoclass_lookup
        self.fx_sources = uctx.fx_sources
        self.user_root = uctx.user_root
        if uctx.data_dir is not None:
            from istota.money.work import bind_db_path  # noqa: PLC0415

            bind_db_path(uctx.data_dir, uctx.db_path)

    def for_user(self, user_key: str) -> Context:
        """Return a shallow copy with the given user activated.

        Safe for concurrent use (each request gets its own copy).
        """
        ctx = copy.copy(self)
        ctx.users = self.users  # share the users dict (read-only)
        ctx.activate_user(user_key)
        return ctx

    def for_default_user(self) -> Context:
        """Return a copy with the single/default user activated."""
        if not self.users:
            return self
        key = next(iter(self.users))
        return self.for_user(key)


pass_ctx = click.make_pass_decorator(Context, ensure=True)


def _resolve(data_dir: Path, raw: str) -> Path:
    """Resolve a path relative to data_dir. Absolute paths are returned as-is."""
    p = Path(raw)
    if p.is_absolute():
        return p
    return data_dir / raw


def resolve_ledger(ledger: str | None, config_ledgers: list[dict]) -> Path:
    if not config_ledgers:
        raise click.ClickException("No ledgers configured")
    if ledger:
        for entry in config_ledgers:
            if entry["name"].lower() == ledger.lower():
                return entry["path"]
        available = [entry["name"] for entry in config_ledgers]
        raise click.ClickException(f"Ledger '{ledger}' not found. Available: {', '.join(available)}")
    return config_ledgers[0]["path"]


def _ledger_scope_name(ledger: str | None, config_ledgers: list[dict]) -> str:
    """The ledger name a transaction rule's scope is matched against.

    ``resolve_ledger`` matches case-insensitively and hands back a *path*, so
    a name has to be recovered separately. The configured spelling is what
    travels rather than the user's ``--ledger`` argument, which is only a
    lookup key and may be cased however they typed it.

    This is deliberately **not** the same string as the scope a profile run
    uses: that one is ``monarch_profiles.ledger``, which the migrations
    carried into the rules' action ledgers, while this one comes from the
    money TOML's ledger list. The two are allowed to differ in case, and the
    engine folds case on the comparison for that reason — a ledger-scoped
    rule matching nothing is indistinguishable from the user having written
    none.

    ``''`` where nothing resolves, which the engine reads as the global scope
    — never a guess, and never the raw argument.
    """
    if not ledger:
        return config_ledgers[0]["name"] if config_ledgers else ""
    for entry in config_ledgers:
        if entry["name"].lower() == ledger.lower():
            return entry["name"]
    return ""


def _require_db(ctx: Context):
    """Get a DB connection or fail."""
    conn = _get_db_conn(ctx)
    if not conn:
        raise click.ClickException("No database configured")
    return conn


def _autoclass_lookup_enabled(ctx: Context) -> bool:
    """Whether this run may send tickers to the third-party metadata API.

    Held symbols are private financial data and the lookup runs outside the
    sandbox's CONNECT allowlist, so the operator gets a switch. Default on —
    an absent attribute (a hand-built Context in a test) reads as on.
    """
    return bool(getattr(ctx, "autoclass_lookup", True))


def _require_active_user(ctx: Context) -> None:
    """Ensure a user is active when multi-user config is used."""
    if not ctx.has_single_user and ctx.active_user is None:
        raise click.ClickException(
            "Multiple users configured. Use --user to select one: "
            + ", ".join(ctx.available_users)
        )


def _require_data_dir(ctx: Context) -> Path:
    """Get data_dir or fail."""
    if not ctx.data_dir:
        _require_active_user(ctx)
        raise click.ClickException("No data_dir configured")
    return ctx.data_dir


def _get_db_conn(ctx: Context):
    if not ctx.db_path:
        return None
    from istota.lib import sqlite_util
    from istota.money.db import init_db
    ctx.db_path.parent.mkdir(parents=True, exist_ok=True)
    init_db(ctx.db_path)
    # timeout=5.0 (sqlite3's own default) and no busy_timeout pragma: stated
    # rather than inherited, because `open_db` defaults to 30 and raising a CLI
    # command's lock budget is a change to what succeeds, not a refactor.
    return sqlite_util.connect(
        ctx.db_path, timeout=5.0, busy_timeout_ms=None, foreign_keys=True,
    )


def _load_invoicing_config(ctx: Context):
    """Parse invoicing config and resolve accounting_path + invoice_output_dir.

    Returns (config, accounting_path, invoice_output_dir) where all paths are
    absolute.  ``invoice_output_dir`` is resolved relative to ``data_dir`` so
    that PDF writes always land inside the data directory, regardless of what
    ``accounting_path`` points to.
    """
    from istota.money import config_store
    if ctx.db_path is None or not config_store.has_invoicing_data(ctx.db_path):
        raise click.ClickException(
            "No invoicing config in the DB for this user. Seed it via "
            "`istota money config import` or `istota money client|company|service add`.",
        )
    config = config_store.load_invoicing(ctx.db_path)
    if ctx.data_dir:
        accounting_path = _resolve(ctx.data_dir, config.accounting_path)
        invoice_output_dir = _resolve(ctx.data_dir, config.invoice_output)
    else:
        accounting_path = Path(config.accounting_path).resolve()
        invoice_output_dir = Path(config.invoice_output).resolve()
    return config, accounting_path, invoice_output_dir


@contextmanager
def _invoice_output_tree(ctx: Context, config):
    """The pinned invoice output tree for a void, or None to keep the path lookup.

    None only where the context has no user root (a context not built by
    ``resolve_for_user``). With one, a walk that refuses yields the empty
    tree, so a void touches no PDF rather than falling back to a path that
    may lead into another user's folder (ISSUE-775).
    """
    if ctx.user_root is None:
        yield None
        return
    from istota.money.invoice_files import NO_OUTPUT_TREE, open_output_tree  # noqa: PLC0415

    invoice_output = config.invoice_output if config is not None else None
    with open_output_tree(ctx.user_root, ctx.data_dir, invoice_output) as tree:
        yield tree or NO_OUTPUT_TREE


def _require_injected_context(ctx) -> "Context":
    """The money CLI runs only with an istota-resolved Context injected.

    There is no standalone config loader anymore — money is part of istota.
    Both entry points (the ``istota money …`` operator CLI and the money skill)
    resolve the user via ``istota.money.resolve_for_user`` (DB-backed) and inject
    the :class:`Context` through ``CliRunner.invoke(obj=...)``.
    """
    if isinstance(ctx.obj, Context) and ctx.obj.users:
        return ctx.obj
    raise click.ClickException(
        "money CLI must be invoked through istota (e.g. `istota money …`); "
        "there is no standalone config.",
    )


@click.group()
@click.option("--user", "-u", "user_key", help="Active user key (resolved by istota)")
@click.pass_context
def cli(ctx, user_key):
    """Money — accounting operations CLI (driven by istota).

    The caller (the ``istota money …`` CLI or the money skill) resolves the
    user's :class:`Context` via ``istota.money.resolve_for_user`` and injects it
    through ``CliRunner.invoke(obj=...)``. There is no file-based config loader.
    """
    mctx = _require_injected_context(ctx)
    if user_key and user_key in mctx.users:
        mctx.activate_user(user_key)


@cli.command("users")
@pass_ctx
def list_users(ctx):
    """List configured users."""
    users = []
    for key in ctx.available_users:
        uctx = ctx.users[key]
        users.append({
            "key": key,
            "data_dir": str(uctx.data_dir),
            "ledger_count": len(uctx.ledgers),
        })
    _output({
        "status": "ok",
        "user_count": len(users),
        "users": users,
    })


# =============================================================================
# Work entry commands
# =============================================================================


def _require_work_store(ctx: Context) -> None:
    """Refuse a work or invoice command while the work log import is blocked.

    The import runs the first time the store opens; a refused or failed one
    leaves every work and invoice command answering with its reason and
    writing nothing (see ``work.py``).
    """
    if ctx is None or ctx.data_dir is None:
        return
    from istota.money.work import WorkStoreBlocked, bind_db_path, ensure_store

    bind_db_path(ctx.data_dir, ctx.db_path)

    try:
        ensure_store(ctx.data_dir)
    except WorkStoreBlocked as exc:
        _output({"status": "error", "error": str(exc)})


@cli.group()
@click.pass_context
def work(click_ctx):
    """Manage work log entries."""
    # `backfill-ids` is the fix for one refusal, so it runs while blocked.
    if click_ctx.invoked_subcommand not in ("migrate", "backfill-ids"):
        _require_work_store(click_ctx.find_object(Context))


@work.command("migrate")
@click.option("--dry-run", is_flag=True, help="Parse, write and verify, then roll back")
@pass_ctx
def work_migrate(ctx, dry_run):
    """Import the TOML work log into money.db.

    Runs automatically the first time the work store opens; this runs it by
    hand, or previews it with --dry-run. A refusal names what to fix.
    """
    from istota.money.work import bind_db_path
    from istota.money.work_migrate import migrate_work_log

    data_dir = _require_data_dir(ctx)
    bind_db_path(data_dir, ctx.db_path)
    report = migrate_work_log(data_dir, dry_run=dry_run, db_path=ctx.db_path)
    if not report.ok:
        _output({"status": "error", "error": f"work log migration blocked: {report.reason}",
                 "migration": report.as_dict()})
        return
    _output({"status": "ok", "migration": report.as_dict()})


@work.command("add")
@click.option("--date", "-d", "entry_date", required=True, help="Date (YYYY-MM-DD)")
@click.option("--client", "-c", required=True, help="Client key")
@click.option("--service", "-s", required=True, help="Service key")
@click.option("--qty", "-q", type=float, help="Quantity (hours, days, etc.)")
@click.option("--amount", "-a", type=float, help="Fixed amount (for 'other' service type)")
@click.option("--discount", type=float, default=0, help="Discount amount")
@click.option("--description", help="Description of work")
@click.option("--entity", "-e", help="Entity override")
@click.option("--separate/--no-separate", default=False,
              help="Always invoice this entry on its own")
@pass_ctx
def work_add(ctx, entry_date, client, service, qty, amount, discount, description, entity,
             separate):
    """Add a work entry."""
    from istota.money.work import add_work_entry

    try:
        datetime.strptime(entry_date, "%Y-%m-%d")
    except ValueError:
        _output({"status": "error", "error": "Invalid date format. Use YYYY-MM-DD"})
        return

    data_dir = _require_data_dir(ctx)
    entry_id = add_work_entry(
        data_dir, entry_date, client.lower(), service,
        qty=qty, amount=amount, discount=discount,
        description=description or "", entity=entity or "", separate=separate,
    )
    _output({"status": "ok", "id": entry_id, "message": f"Added work entry #{entry_id}"})


@work.command("list")
@click.option("--client", "-c", help="Filter by client")
@click.option("--period", "-p", help="Filter by period (YYYY-MM)")
@click.option("--uninvoiced", is_flag=True, help="Show only uninvoiced entries")
@click.option("--invoiced", is_flag=True, help="Show only invoiced entries")
@pass_ctx
def work_list(ctx, client, period, uninvoiced, invoiced):
    """List work entries."""
    from istota.money.work import list_work_entries

    invoiced_filter = None
    if uninvoiced:
        invoiced_filter = False
    elif invoiced:
        invoiced_filter = True

    data_dir = _require_data_dir(ctx)
    entries = list_work_entries(data_dir, client=client, invoiced=invoiced_filter, period=period)

    _output({
        "status": "ok",
        "count": len(entries),
        "entries": [
            {
                "id": e.id,
                "uid": e.uid or None,
                "date": e.date.isoformat(),
                "client": e.client,
                "service": e.service,
                "qty": e.qty,
                "amount": e.amount,
                "discount": e.discount,
                "description": e.description,
                "entity": e.entity or None,
                "separate": e.separate,
                "invoice": e.invoice or None,
                "paid_date": e.paid_date.isoformat() if e.paid_date else None,
            }
            for e in entries
        ],
    })


@work.command("export")
@click.option("--format", "fmt", type=click.Choice(["csv", "json"]), default="csv",
              show_default=True, help="csv for a spreadsheet, json for a complete copy")
@click.option("--year", type=click.IntRange(1, 9999), help="Only entries dated in this year")
@click.option("--out", type=click.Path(dir_okay=False, path_type=Path),
              help="Write here instead of to stdout")
@pass_ctx
def work_export_cmd(ctx, fmt, year, out):
    """Export work entries and invoices, read-only."""
    from istota.money import work_export

    data_dir = _require_data_dir(ctx)
    export = work_export.collect(data_dir, year=year)
    text = work_export.render(export, fmt)
    if out is None:
        click.echo(text, nl=False)
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    _output({
        "status": "ok", "path": str(out), "format": fmt, "year": year,
        "entries": len(export.entries), "invoices": len(export.invoices),
    })


@work.command("backfill-ids")
@pass_ctx
def work_backfill_ids(ctx):
    """Stamp a stable ``uid`` on every work entry lacking one.

    Idempotent. Runs automatically on money workspace init; exposed here for
    operators who hand-add entries to the year files.
    """
    from istota.money.work import backfill_work_ids

    data_dir = _require_data_dir(ctx)
    stamped = backfill_work_ids(data_dir)
    _output({
        "status": "ok",
        "stamped": stamped,
        "message": f"Stamped {stamped} work {'entry' if stamped == 1 else 'entries'}",
    })


@work.command("remove")
@click.argument("entry_id", type=int)
@pass_ctx
def work_remove(ctx, entry_id):
    """Remove an uninvoiced work entry."""
    from istota.money.work import remove_work_entry

    data_dir = _require_data_dir(ctx)
    if remove_work_entry(data_dir, entry_id):
        _output({"status": "ok", "message": f"Removed work entry #{entry_id}"})
    else:
        _output({"status": "error", "error": f"Entry #{entry_id} not found or already invoiced"})


@work.command("update")
@click.argument("entry_id", type=int)
@click.option("--date", "-d", "entry_date", help="Date (YYYY-MM-DD)")
@click.option("--client", "-c", help="Client key")
@click.option("--service", "-s", help="Service key")
@click.option("--qty", "-q", type=float, help="Quantity")
@click.option("--amount", "-a", type=float, help="Fixed amount")
@click.option("--discount", type=float, help="Discount")
@click.option("--description", help="Description")
@click.option("--entity", "-e", help="Entity override")
@click.option("--invoice", help="Manually assign invoice number")
@click.option("--separate/--no-separate", default=None,
              help="Invoice this entry on its own, or bundle it as usual")
@pass_ctx
def work_update(ctx, entry_id, entry_date, client, service, qty, amount, discount, description,
                entity, invoice, separate):
    """Update a work entry."""
    from istota.money.work import update_work_entry

    fields = {}
    if entry_date is not None:
        fields["date"] = entry_date
    if client is not None:
        fields["client"] = client.lower()
    if service is not None:
        fields["service"] = service
    if qty is not None:
        fields["qty"] = qty
    if amount is not None:
        fields["amount"] = amount
    if discount is not None:
        fields["discount"] = discount
    if description is not None:
        fields["description"] = description
    if entity is not None:
        fields["entity"] = entity
    if invoice is not None:
        fields["invoice"] = invoice
    if separate is not None:
        fields["separate"] = separate

    if not fields:
        _output({"status": "error", "error": "No fields to update"})
        return

    data_dir = _require_data_dir(ctx)
    try:
        updated = update_work_entry(data_dir, entry_id, **fields)
    except ValueError as exc:
        _output({"status": "error", "error": str(exc)})
        return
    if updated:
        _output({"status": "ok", "message": f"Updated work entry #{entry_id}"})
    else:
        _output({"status": "error", "error": f"Entry #{entry_id} not found or already invoiced"})


# =============================================================================
# Ledger commands
# =============================================================================


@cli.command("list")
@pass_ctx
def list_ledgers(ctx):
    """List available ledgers."""
    _require_active_user(ctx)
    if ctx.ledgers:
        tax_ledger = None
        shows_transfers: set[str] = set()
        if ctx.db_path is not None:
            from istota.money.config_store import get_tax_ledger, list_ledger_settings

            tax_ledger = get_tax_ledger(ctx.db_path)
            shows_transfers = {
                row["ledger"] for row in list_ledger_settings(ctx.db_path) if row["show_transfers"]
            }
        _output({
            "status": "ok",
            "ledger_count": len(ctx.ledgers),
            "ledgers": [
                {"name": e["name"], "path": str(e["path"]),
                 "tax_ledger": str(e["name"]).lower() == tax_ledger,
                 "show_transfers": str(e["name"]).lower() in shows_transfers}
                for e in ctx.ledgers
            ],
        })
    else:
        _output({"status": "error", "error": "No ledgers configured"})


@cli.command()
@click.option("--ledger", "-l", help="Ledger name")
@pass_ctx
def check(ctx, ledger):
    """Validate ledger file."""
    from istota.money.core.ledger import check as ledger_check
    _output(ledger_check(resolve_ledger(ledger, ctx.ledgers)))


@cli.command()
@click.option("--account", "-a", help="Filter by account pattern (regex)")
@click.option("--ledger", "-l", help="Ledger name")
@pass_ctx
def balances(ctx, account, ledger):
    """Show account balances."""
    from istota.money.core.ledger import balances as ledger_balances
    _output(ledger_balances(resolve_ledger(ledger, ctx.ledgers), account))


@cli.command()
@click.argument("bql")
@click.option("--ledger", "-l", help="Ledger name")
@pass_ctx
def query(ctx, bql, ledger):
    """Run a BQL query."""
    from istota.money.core.ledger import query as ledger_query
    _output(ledger_query(resolve_ledger(ledger, ctx.ledgers), bql))


@cli.command()
@click.argument("report_type", type=click.Choice(["income-statement", "balance-sheet"]))
@click.option("--year", "-y", type=int, help="Year for report")
@click.option("--ledger", "-l", help="Ledger name")
@pass_ctx
def report(ctx, report_type, year, ledger):
    """Generate financial report."""
    from istota.money.core.ledger import report as ledger_report
    _output(ledger_report(resolve_ledger(ledger, ctx.ledgers), report_type, year))


@cli.command()
@click.argument("symbol")
@click.option("--ledger", "-l", help="Ledger name")
@pass_ctx
@requires_feature("money_tax")
def lots(ctx, symbol, ledger):
    """Show open lots for a security. Experimental — gated by ``money_tax``."""
    from istota.money.core.ledger import lots as ledger_lots
    _output(ledger_lots(resolve_ledger(ledger, ctx.ledgers), symbol))


@cli.command("wash-sales")
@click.option("--year", "-y", type=int, help="Year to analyze")
@click.option("--ledger", "-l", help="Ledger name")
@pass_ctx
@requires_feature("money_wash_sales")
def wash_sales(ctx, year, ledger):
    """Detect wash sale violations. Experimental — gated by ``money_wash_sales``."""
    from istota.money.core.ledger import wash_sales as ledger_wash_sales
    _output(ledger_wash_sales(resolve_ledger(ledger, ctx.ledgers), year))


# =============================================================================
# Transaction commands
# =============================================================================


@cli.command("backfill-ids")
@click.option("--ledger", "-l", help="Ledger name")
@pass_ctx
def backfill_ids(ctx, ledger):
    """Stamp a stable ``id:`` on every transaction lacking one.

    One-time, idempotent migration that makes transactions editable. Backs up
    each touched file, validates with ``bean-check``, and rolls back on
    failure.
    """
    from istota.money.core.edit import backfill_ledger_ids
    _output(backfill_ledger_ids(resolve_ledger(ledger, ctx.ledgers)))


@cli.command("rename-account")
@click.argument("old")
@click.argument("new")
@click.option("--ledger", "-l", help="Ledger name")
@click.option("--merge", is_flag=True, help="Merge into NEW when the ledger already has it")
@click.option(
    "--all-ledgers", is_flag=True, help="Also rename every other ledger whose files use OLD",
)
@click.option("--dry-run", is_flag=True, help="Count what would change and write nothing")
@pass_ctx
def rename_account(ctx, old, new, ledger, merge, all_ledgers, dry_run):
    """Rename an account and its subaccounts in a ledger and in every money store.

    The ledger's files, its import accounts, routes, categories, rules,
    Monarch profiles and synced rows, the store's bookings and invoicing
    change together; a ledger that fails ``bean-check`` afterwards is put
    back and the database is left as it was. A setting that applies to every
    ledger is renamed only when no other ledger still uses OLD, or with
    ``--all-ledgers``.
    """
    from istota.money.account_rename import rename_account as do_rename

    _require_active_user(ctx)
    resolve_ledger(ledger, ctx.ledgers)
    if ctx.db_path is None:
        raise click.ClickException("No money database for this user")
    name = _ledger_scope_name(ledger, ctx.ledgers)
    _output(do_rename(
        ctx.db_path, ctx.ledgers, name, old, new,
        merge=merge, all_ledgers=all_ledgers, dry_run=dry_run,
    ))


@cli.command("add-transaction")
@click.option("--date", "-d", "txn_date", required=True, help="Transaction date (YYYY-MM-DD)")
@click.option("--payee", "-p", required=True, help="Payee name")
@click.option("--narration", "-n", required=True, help="Transaction description")
@click.option("--debit", required=True, help="Debit account")
@click.option("--credit", required=True, help="Credit account")
@click.option("--amount", "-a", required=True, help="Transaction amount, rounded half up to cents")
@click.option("--currency", default="USD", help="Currency")
@click.option("--ledger", "-l", help="Ledger name")
@pass_ctx
def add_transaction(ctx, txn_date, payee, narration, debit, credit, amount, currency, ledger):
    """Add a transaction to the ledger."""
    from istota.money.core.transactions import add_transaction as core_add
    try:
        parsed_date = datetime.strptime(txn_date, "%Y-%m-%d").date()
    except ValueError:
        _output({"status": "error", "error": "Invalid date format. Use YYYY-MM-DD"})
        return
    _output(core_add(
        resolve_ledger(ledger, ctx.ledgers),
        parsed_date, payee, narration, debit, credit, amount, currency,
    ))


@cli.command("edit-transaction")
@click.option("--id", "txn_id", required=True, help="Stable transaction id")
@click.option("--old-account", help="Account of the posting to edit; required with --account or --position")
@click.option("--old-position", help="Amount of the posting to edit, when its account is on several legs")
@click.option("--date", "-d", "new_date", help="New date (YYYY-MM-DD)")
@click.option("--payee", "-p", "new_payee", help="New payee")
@click.option("--narration", "-n", "new_narration", help="New narration")
@click.option("--account", "-a", "new_account", help="New posting account")
@click.option("--position", "new_position", help="New posting amount (e.g. '-12.50 USD')")
@click.option("--ledger", "-l", help="Ledger name")
@pass_ctx
def edit_transaction(
    ctx, txn_id, old_account, old_position,
    new_date, new_payee, new_narration, new_account, new_position, ledger,
):
    """Edit a transaction located by its stable ``id:`` metadata.

    Validates the result with ``bean-check`` and rolls back on failure (e.g.
    an amount edit that unbalances the entry).
    """
    from istota.money.core.edit import edit_transaction as core_edit

    if new_date:
        try:
            datetime.strptime(new_date, "%Y-%m-%d")
        except ValueError:
            _output({"status": "error", "error": "Invalid date format. Use YYYY-MM-DD"})
            return

    _output(core_edit(
        resolve_ledger(ledger, ctx.ledgers),
        txn_id,
        old_account=old_account,
        old_position=old_position,
        new_date=new_date,
        new_payee=new_payee,
        new_narration=new_narration,
        new_account=new_account,
        new_position=new_position,
    ))


@cli.command("import-csv")
@click.argument("file", type=click.Path(exists=True))
@click.option("--account", "-a", required=True, help="Bank/credit card account")
@click.option("--tag", "-t", multiple=True, help="Only include transactions with this tag")
@click.option("--exclude-tag", "-x", multiple=True, help="Exclude transactions with this tag")
@click.option("--ledger", "-l", help="Ledger name")
@pass_ctx
def import_csv(ctx, file, account, tag, exclude_tag, ledger):
    """Import transactions from Monarch Money CSV export."""
    from istota.money import intake_ops
    from istota.money.core.transactions import import_csv as core_import
    db_conn = _get_db_conn(ctx)
    # A Monarch sync reads what is booked before it appends, so it must not
    # run at the same time.
    lock = (
        intake_ops.import_lock(ctx.db_path, wait_seconds=IMPORT_LOCK_WAIT_SECONDS)
        if ctx.db_path else nullcontext()
    )
    try:
        with lock:
            result = core_import(
                ledger_path=resolve_ledger(ledger, ctx.ledgers),
                file_path=Path(file), account=account, db_conn=db_conn,
                include_tags=list(tag) if tag else None,
                exclude_tags=list(exclude_tag) if exclude_tag else None,
                db_path=ctx.db_path,
                ledger_name=_ledger_scope_name(ledger, ctx.ledgers),
            )
            if db_conn:
                db_conn.commit()
        _output(result)
    except intake_ops.ImportBusy as exc:
        _output({"status": "error", "error": str(exc), "busy": True})
    finally:
        if db_conn:
            db_conn.commit()
            db_conn.close()


# Longer than one Monarch fetch.
IMPORT_LOCK_WAIT_SECONDS = 120.0


def _run_monarch_sync(
    ctx,
    dry_run: bool,
    ledger: str | None,
    *,
    match_invoices: bool = True,
    tolerance: float = 0.0,
    deliver_reviews: bool = False,
) -> dict:
    """Sync from Monarch, then settle the invoices the new credits pay for.

    Used by the ``sync-monarch`` command and folded into ``run-scheduled``
    so periodic syncs happen as part of the daily run.

    Matching (ISSUE-083) runs after the ledger write and never on a dry run.
    It is reported under ``invoice_matching`` on whichever result carries the
    transactions — the flat result, or each profile's.
    """
    result = _sync_monarch_ledgers(ctx, dry_run, ledger)
    if match_invoices and not dry_run:
        _apply_invoice_matching(ctx, result, tolerance, deliver_reviews=deliver_reviews)
    # ``imported`` is plumbing for the matcher, not output. Every other
    # row-level detail in this result is a count or the capped `booked` list,
    # and this one would put a record per booked transaction into a skill
    # response that goes straight into a prompt — hundreds on a first sync.
    for sync_result in _sync_results(result):
        sync_result.pop("imported", None)
    return result


def _monarch_session_present(ctx) -> bool:
    """A Monarch session to sync with: read into `ctx.secrets`, or stored for
    the user but unreadable here, so the sync runs and its failure is reported
    rather than the daily run skipping Monarch without a word."""
    monarch = (getattr(ctx, "secrets", None) or {}).get("monarch") or {}
    if monarch.get("session_id"):
        return True
    framework_db = getattr(ctx, "framework_db_path", None)
    user_id = getattr(ctx, "active_user", None)
    if framework_db is None or not user_id:
        return False
    from istota.credentials.store import secret_exists

    try:
        return secret_exists(framework_db, user_id, "monarch", "session_id")
    except Exception:  # noqa: BLE001 - no readable framework DB is no session
        return False


def _sync_monarch_ledgers(ctx, dry_run: bool, ledger: str | None) -> dict:
    """Run the Monarch sync itself, across profiles or a single ledger.

    A user switched to `intake_mode = 'store'` syncs into the transaction
    store instead (`monarch_intake.sync_to_store`), whose answer has the
    same `{"profiles": [...]}` envelope, one element per ledger.

    Either way a real run holds the import lock, and waits for it up to
    `IMPORT_LOCK_WAIT_SECONDS`: the daily run and a user's own sync job often
    start in the same minute, and giving up at once would skip the ledgers
    the other does not cover. A lock still held then answers
    `{"status": "skipped", "reason": "busy"}`.
    """
    from istota.money import config_store, intake_ops
    if ctx.db_path is not None and config_store.monarch_intake_mode(ctx.db_path) == "store":
        from istota.money import monarch_intake

        if ledger:
            return {
                "status": "error",
                "error": "Monarch syncs into the transaction store for this user, which "
                         "books every ledger from one sync; --ledger does not apply.",
            }
        return monarch_intake.sync_to_store(
            ctx, dry_run=dry_run, wait_seconds=IMPORT_LOCK_WAIT_SECONDS,
        )
    if ctx.db_path is None or not config_store.has_monarch_data(ctx.db_path):
        return {
            "status": "error",
            "error": "No monarch config in the DB for this user. Seed it via "
                     "`istota money monarch …` or `istota money config import`.",
        }
    if dry_run:
        return _sync_monarch_profiles(ctx, True, ledger)
    try:
        with intake_ops.import_lock(ctx.db_path, wait_seconds=IMPORT_LOCK_WAIT_SECONDS):
            if config_store.monarch_intake_mode(ctx.db_path) != "store":
                return _sync_monarch_profiles(ctx, False, ledger)
    except intake_ops.ImportBusy:
        return {"status": "skipped", "reason": "busy"}
    # A switch to the store held the lock and finished while this waited.
    return _sync_monarch_ledgers(ctx, dry_run, ledger)


def _sync_monarch_profiles(ctx, dry_run: bool, ledger: str | None) -> dict:
    """The legacy sync, across profiles or a single ledger.

    A real run is called under the import lock: which rows are already booked
    is read before the ledger is written, so two at once would book them twice.
    """
    from istota.money import config_store
    from istota.money.core.transactions import (
        annotate_rule_drops,
        load_import_rules,
        load_import_rules_for_ledgers,
        load_monarch_cutover,
        sync_all_profiles,
        sync_monarch as core_sync,
    )
    config = config_store.load_monarch(ctx.db_path, secrets=ctx.secrets)
    db_conn = _get_db_conn(ctx)
    try:
        if ledger:
            # Specific ledger: find matching profile(s) or use flat config
            ledger_path = resolve_ledger(ledger, ctx.ledgers)
            matching = [p for p in config.profiles if p.ledger.lower() == ledger.lower()]
            if matching:
                # Sync only the matching profile(s)
                import asyncio
                from istota.money.core.transactions import fetch_monarch_transactions
                lookback = max(p.sync.lookback_days for p in matching)
                with config_store.monarch_session_watch(ctx.db_path):
                    txns = asyncio.run(fetch_monarch_transactions(config, lookback))
                from istota.money.core.models import MonarchConfig as MC
                # Ahead of the loop: see load_import_rules_for_ledgers.
                rules_by_ledger = load_import_rules_for_ledgers(
                    ctx.db_path, [p.ledger for p in matching], "monarch-api",
                )
                cutover = load_monarch_cutover(ctx.db_path)
                results = []
                for profile in matching:
                    profile_config = MC(
                        credentials=config.credentials,
                        sync=profile.sync,
                        accounts=profile.accounts,
                        categories=profile.categories,
                        tags=profile.tags,
                    )
                    rules, dropped = rules_by_ledger[profile.ledger]
                    r = annotate_rule_drops(
                        core_sync(
                            ledger_path, profile_config, db_conn=db_conn,
                            dry_run=dry_run, transactions=txns,
                            profile=profile.name, rules=rules, cutover=cutover,
                        ),
                        dropped,
                    )
                    r["name"] = profile.name
                    r["ledger"] = _ledger_scope_name(ledger, ctx.ledgers)
                    results.append(r)
                return {"status": "ok", "profiles": results}
            else:
                # A ledger no profile claims. On a deployment that has
                # profiles this is the only way such a ledger is ever synced,
                # which is why the migrated global rules cannot be dropped:
                # they are the whole rule set this branch sees.
                rules, dropped = load_import_rules(
                    ctx.db_path, _ledger_scope_name(ledger, ctx.ledgers),
                    "monarch-api",
                )
                result = annotate_rule_drops(
                    core_sync(
                        ledger_path, config, db_conn=db_conn, dry_run=dry_run,
                        rules=rules, cutover=load_monarch_cutover(ctx.db_path),
                    ),
                    dropped,
                )
                result["ledger"] = _ledger_scope_name(ledger, ctx.ledgers)
                return result
        else:
            return sync_all_profiles(
                config, ctx.ledgers, db_conn=db_conn, dry_run=dry_run,
                db_path=ctx.db_path,
            )
    except config_store.RulesNotMigratedError as exc:
        # Raised by the rule load, before anything is booked; as an answer
        # rather than an exception so `run-scheduled` still does its invoicing.
        return {"status": "error", "error": str(exc)}
    finally:
        if db_conn:
            db_conn.commit()
            db_conn.close()


def _sync_results(result: dict) -> list[dict]:
    """The per-ledger sync results inside a ``_sync_monarch_ledgers`` return.

    Three shapes come back from that function: a flat ``sync_monarch`` result,
    and two ``{"profiles": [...]}`` envelopes. Normalising here keeps the
    matcher from caring which one it got.
    """
    if result.get("status") != "ok":
        return []
    profiles = result.get("profiles")
    if isinstance(profiles, list):
        return [p for p in profiles if isinstance(p, dict) and p.get("status") == "ok"]
    return [result]


def _tolerance_error(tolerance: float) -> str | None:
    """Reject a `--tolerance` the matcher can't use, before anything runs.

    Click's `type=float` accepts `nan` and `inf`, and both slip past a plain
    `< 0` test — NaN because every comparison with it is False. Caught here so
    the failure is a JSON error envelope rather than a traceback out of a sync
    that has already written the ledger.
    """
    import math

    if math.isnan(tolerance):
        return "--tolerance must be a number, got nan"
    if math.isinf(tolerance):
        return "--tolerance must be finite"
    if tolerance < 0:
        return "--tolerance must not be negative"
    return None


def _match_after_change(ctx, config, *, tolerance=0.0, deliver_reviews=False) -> dict:
    """Match the ledger's credits after an invoice is issued (ISSUE-1285).

    A credit booked before its invoice was recorded, dated on or after the
    issue date, settles then rather than at the next sync. Best-effort, and
    never on a dry run.
    """
    from istota.money.invoice_review import match_open_invoices, notice_publisher

    if ctx.data_dir is None or ctx.db_path is None:
        return {}
    return match_open_invoices(
        config, ctx.data_dir, ctx.db_path, ctx.ledgers, tolerance=tolerance,
        publish=notice_publisher(ctx.framework_config, ctx.framework_db_path,
                                 ctx.active_user, deliver_reviews=deliver_reviews),
    )


def _apply_invoice_matching(ctx, result: dict, tolerance: float, *, deliver_reviews=False) -> None:
    """Settle the invoices this sync's credits pay for, in place on ``result``.

    Best-effort, and the whole body is guarded to make that true. By the time
    this runs the ledger has already been appended to, the staging file
    written and the dedup rows committed; raising here would report a failure
    for work that succeeded, and on the ``run-scheduled`` cron path would also
    stop the invoice generation that follows. A malformed work-entry TOML must
    not be able to break a bank sync. Everything is logged and skipped.
    """
    try:
        _match_invoices_unguarded(ctx, result, tolerance, deliver_reviews=deliver_reviews)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("istota.money.cli").warning(
            "auto-match: skipped after a successful sync: %s", exc, exc_info=True,
        )


def _match_invoices_unguarded(ctx, result: dict, tolerance: float, *, deliver_reviews=False) -> None:
    """The body of :func:`_apply_invoice_matching`. Never call directly."""
    from istota.money.core.invoice_matching import summarize_matches
    from istota.money.invoice_review import Credit, match_payments, notice_publisher

    log = logging.getLogger("istota.money.cli")

    sync_results = _sync_results(result)
    if not sync_results or ctx.data_dir is None:
        return

    try:
        config, _, _ = _load_invoicing_config(ctx)
    except click.ClickException:
        return  # invoicing isn't configured for this user; nothing to match

    # Every profile's credits are matched in one pass, not per profile.
    # ``sync_all_profiles`` fetches from Monarch once and hands the same
    # transaction list to each profile, and dedup is per profile, so one
    # credit can legitimately land in two profiles' ``imported`` lists.
    # Matching per profile would let the first one settle an invoice and
    # leave the second silently unreported — and which one won would depend
    # on profile order. One pass makes the whole run's contention visible.
    owner_of_credit: dict[str, int] = {}
    imported: list[Credit] = []
    for index, sync_result in enumerate(sync_results):
        for row in sync_result.get("imported") or []:
            try:
                paid_on = datetime.strptime(row["date"], "%Y-%m-%d").date()
            except (KeyError, TypeError, ValueError):
                # Can't happen today — `imported` always carries an ISO date
                # from a `date`. Logged rather than passed over silently
                # because if the shape of `imported` ever changes, the failure
                # mode is every credit becoming invisible to the matcher.
                log.warning("auto-match: unusable date on an imported row: %r",
                            row.get("date"))
                continue
            owner_of_credit.setdefault(row.get("ledger_txn_id", ""), index)
            imported.append(Credit(
                ledger_txn_id=row.get("ledger_txn_id", ""), date=paid_on,
                amount=row.get("amount") or 0.0, payee=row.get("payee", ""),
                account=row.get("account", ""), ledger=sync_result.get("ledger", ""),
                income_account=row.get("income_account", ""),
                monarch_id=row.get("monarch_id", ""), profile=sync_result.get("name", ""),
                # The legacy profile sync books USD only and names no currency.
                currency=row.get("currency") or "USD",
            ))

    run = match_payments(
        config, ctx.data_dir, ctx.db_path, ctx.ledgers, tolerance=tolerance, imported=imported,
        publish=notice_publisher(ctx.framework_config, ctx.framework_db_path, ctx.active_user,
                                 deliver_reviews=deliver_reviews),
    )

    # A skip goes in the result and the bell; a log line reaches nobody
    # (ISSUE-1284). Only a run that brought in a credit has one to report.
    skipped = run.skipped if any(credit.amount > 0 for credit in imported) else {}
    skipped_rows = [{"entity": entity, "reason": reason} for entity, reason in skipped.items()]
    if skipped_rows:
        from istota.notifications.resolvers import invoice_match
        for entity, reason in skipped.items():
            invoice_match.publish_skip(
                ctx.framework_config, ctx.framework_db_path, ctx.active_user,
                entity, reason, deliver=deliver_reviews,
            )

    note = ""
    bank_accounts = {inv.bank_account for inv in run.open_invoices if inv.bank_account}
    credits = [credit for credit in imported if credit.amount > 0]
    if bank_accounts and credits and not any(c.account in bank_accounts for c in credits):
        accounts = ", ".join(sorted(bank_accounts))
        note = f"no synced credit landed in an invoicing bank account ({accounts})"

    # Each profile reports the verdicts on its own credits. A credit from an
    # earlier sync goes to the profile that books its ledger, else the first.
    owner_of_ledger: dict[str, int] = {}
    for index, sync_result in enumerate(sync_results):
        owner_of_ledger.setdefault(sync_result.get("ledger", ""), index)
    matches_per_owner: list[list] = [[] for _ in sync_results]
    for credit, match in run.verdicts:
        owner = owner_of_credit.get(credit.ledger_txn_id,
                                    owner_of_ledger.get(credit.ledger, 0))
        matches_per_owner[owner].append(match)

    for sync_result, owned in zip(sync_results, matches_per_owner):
        summary = summarize_matches(owned, run.open_invoices)
        if summary:
            summary["tolerance"] = tolerance
            sync_result["invoice_matching"] = summary
    if note:
        sync_results[0].setdefault("invoice_matching", {})["note"] = note
    if skipped_rows:
        sync_results[0].setdefault("invoice_matching", {})["skipped"] = skipped_rows


@cli.command("sync-monarch")
@click.option("--dry-run", is_flag=True, help="Preview without writing")
@click.option("--ledger", "-l", help="Ledger name")
@click.option("--match-invoices/--no-match-invoices", default=True,
              help="Mark an open invoice paid when a synced credit uniquely fits it")
@click.option("--tolerance", type=float, default=0.0, show_default=True,
              help="Dollar slack allowed between a credit and an invoice total")
@pass_ctx
def sync_monarch(ctx, dry_run, ledger, match_invoices, tolerance):
    """Sync transactions from Monarch Money API.

    Without --ledger, syncs all configured profiles (or the default ledger
    if no profiles are defined). With --ledger, syncs only profiles targeting
    that ledger.

    A credit that uniquely fits one open invoice marks it paid without
    posting to the ledger — the sync already booked the income. Two invoices
    that fit, or two credits that fit one invoice, are reported under
    ``invoice_matching.review`` instead of guessed at.
    """
    error = _tolerance_error(tolerance)
    if error:
        _output({"status": "error", "error": error})
        return
    _output(_run_monarch_sync(
        ctx, dry_run, ledger,
        match_invoices=match_invoices, tolerance=tolerance, deliver_reviews=False,
    ))


@cli.command("debug-monarch")
@pass_ctx
def debug_monarch(ctx):
    """Health-check Monarch credentials.

    Calls the cheapest possible GraphQL query (``me { id email }``) so
    operators / heartbeats can quickly tell whether the stored cookies
    still authenticate. Output is a JSON envelope:

    - ``{"status":"ok", "auth_ok":true, "who":{...}}`` on success
    - ``{"status":"error", "auth_ok":false, "error":"..."}`` on rejection
      or missing creds.
    """
    import asyncio

    from istota.money import config_store
    from istota.money._vendor.monarch_client import (
        MonarchAuthError, MonarchClient, MonarchCookieAuth,
    )

    if ctx.db_path is None or not (
        config_store.has_monarch_data(ctx.db_path)
        or config_store.monarch_intake_mode(ctx.db_path) == "store"
    ):
        _output({
            "status": "error", "auth_ok": False,
            "error": "No monarch config in the DB for this user",
        })
        return
    config = config_store.load_monarch(ctx.db_path, secrets=ctx.secrets)

    creds = config.credentials
    if not (creds.session_id and creds.csrftoken):
        _output({
            "status": "error", "auth_ok": False,
            "error": "Not signed in to Monarch. Sign in on the money settings page.",
        })
        return

    async def _probe() -> dict:
        client = MonarchClient(MonarchCookieAuth(
            session_id=creds.session_id, csrftoken=creds.csrftoken,
        ))
        return await client.whoami()

    try:
        who = asyncio.run(_probe())
    except MonarchAuthError as exc:
        _output({"status": "error", "auth_ok": False, "error": str(exc)})
        return
    except Exception as exc:  # noqa: BLE001
        _output({"status": "error", "auth_ok": False, "error": str(exc)})
        return
    _output({"status": "ok", "auth_ok": True, "who": who})


# =============================================================================
# Invoice commands
# =============================================================================


@cli.group()
@click.pass_context
def invoice(click_ctx):
    """Invoice management."""
    _require_work_store(click_ctx.find_object(Context))


@invoice.command("generate")
@click.option(
    "--period", "-p", metavar="YYYY-MM",
    help="Bill unbilled work dated on or before the end of this month "
         "(earlier months included)",
)
@click.option("--client", "-c", help="Filter by client key")
@click.option("--entity", "-e", help="Filter by entity key")
@click.option(
    "--entry", "entry_uids", multiple=True, metavar="UID",
    help="Bill exactly this entry (repeatable); --period is ignored",
)
@click.option("--dry-run", is_flag=True, help="Preview without generating files")
@pass_ctx
def invoice_generate(ctx, period, client, entity, entry_uids, dry_run):
    """Generate invoices for uninvoiced work entries.

    A client refused on tax grounds (a Polish entity's invoice that cannot be
    issued as it stands) is skipped; the run exits 1 naming it, with the
    invoices it did issue.
    """
    from istota.money.core.invoicing import InvoicesRefused, generate_invoices_for_period
    from istota.money.core.vat import InvoiceTaxError

    try:
        config, accounting_path, invoice_output_dir = _load_invoicing_config(ctx)
    except click.ClickException as e:
        _output({"status": "error", "error": str(e)})
        return

    data_dir = _require_data_dir(ctx)
    refused: list[dict] = []
    try:
        # Each invoice records its monthly client's schedule state in the
        # transaction that issues it.
        results = generate_invoices_for_period(
            config=config, config_path=ctx.invoicing_config_path,
            accounting_path=accounting_path, data_dir=data_dir,
            period=period, client_filter=client,
            entity_filter=entity, dry_run=dry_run,
            invoice_output_dir=invoice_output_dir,
            db_path=ctx.db_path, record_schedule=True,
            entry_uids=list(entry_uids) or None, user_root=ctx.user_root,
            nbp="NBP" in ctx.fx_sources,
        )
    except InvoicesRefused as e:
        if not dry_run:
            return _refused_generation(ctx, config, e)
        # A preview reports what issuing would refuse beside what it would issue.
        results, refused = e.issued, e.refused
    except InvoiceTaxError as e:
        return _refused_generation(ctx, config, e)
    except Exception as e:
        _output({"status": "error", "error": str(e)})
        return

    if not results and not refused:
        period_desc = f" for period {period}" if period and not entry_uids else ""
        _output({"status": "ok", "message": f"No uninvoiced entries found{period_desc}", "invoices": []})
        return

    total = sum(r["total"] for r in results)
    result = {
        "status": "ok",
        "invoice_count": len(results),
        "total": round(total, 2),
        "dry_run": dry_run,
        "invoices": results,
    }
    if dry_run:
        result["refused"] = refused
    if period:
        result["period"] = period
    for invoice_result in results:
        for web_only in ("client_key", "entry_uids", "entry_descriptions"):
            invoice_result.pop(web_only, None)
    if not dry_run:
        _publish_exempt_limit(ctx, config, results)
        matching = _match_after_change(ctx, config)
        if matching:
            result["invoice_matching"] = matching
    _output(result)


def _refused_generation(ctx, config, e) -> None:
    """A run refused on tax grounds: the code, every refusal, and what did issue."""
    issued = getattr(e, "issued", [])
    _publish_exempt_limit(ctx, config, issued)
    for invoice_result in issued:
        for web_only in ("client_key", "entry_uids", "entry_descriptions"):
            invoice_result.pop(web_only, None)
    result = {
        "status": "error", "error": e.message, "code": e.code,
        "refused": getattr(e, "refused", []), "invoices": issued,
    }
    matching = _match_after_change(ctx, config) if issued else {}
    if matching:
        result["invoice_matching"] = matching
    _output(result)


@invoice.command("list")
@click.option("--client", "-c", help="Filter by client")
@click.option("--all", "-a", "show_all", is_flag=True, help="Show all invoices (including paid)")
@click.option("--active", is_flag=True, help="Leave voided invoices out")
@pass_ctx
def invoice_list(ctx, client, show_all, active):
    """List invoices: outstanding and voided by default, paid with --all."""
    from istota.money.core.invoicing import invoice_summary
    from istota.money.work import list_invoices

    try:
        config, _, _ = _load_invoicing_config(ctx)
    except click.ClickException as e:
        _output({"status": "error", "error": str(e)})
        return

    data_dir = _require_data_dir(ctx)
    invoices = []
    for record in list_invoices(data_dir, client=client, include_voided=not active):
        if record.status == "paid" and not show_all:
            continue
        invoices.append(invoice_summary(record, config))

    outstanding = [i for i in invoices if i["status"] == "outstanding"]
    _output({
        "status": "ok",
        "invoice_count": len(invoices),
        "outstanding_count": len(outstanding),
        "invoices": invoices,
    })


@invoice.command("paid")
@click.argument("invoice_number")
@click.option("--date", "-d", "payment_date", required=True, help="Payment date (YYYY-MM-DD)")
@click.option("--bank", "-b", help="Bank account")
@click.option("--no-post", is_flag=True, help="Skip ledger posting")
@click.option("--ledger", "-l", help="Ledger name")
@pass_ctx
def invoice_paid(ctx, invoice_number, payment_date, bank, no_post, ledger):
    """Record payment for an invoice.

    Books its income in the ledger once: an entry an earlier 'invoice paid'
    booked and that still stands is linked to, not booked again.
    """
    from istota.money.core.ids import new_txn_id
    from istota.money.core.invoicing import (
        InvoiceIssueBusy, client_config_for, create_income_posting, invoice_currency,
        invoice_income_lines, resolve_bank_account, resolve_invoice_entity,
    )
    from istota.money.invoice_payment import EarlierBooking, new_booking, record_booked_payment
    from istota.money.work import get_entries_for_invoice, get_invoice

    try:
        parsed_date = datetime.strptime(payment_date, "%Y-%m-%d").date()
    except ValueError:
        _output({"status": "error", "error": "Invalid date format. Use YYYY-MM-DD"})
        return

    try:
        config, _, _ = _load_invoicing_config(ctx)
    except click.ClickException as e:
        _output({"status": "error", "error": str(e)})
        return

    data_dir = _require_data_dir(ctx)
    entries = get_entries_for_invoice(data_dir, invoice_number)
    if not entries:
        _output({"status": "error", "error": f"Invoice {invoice_number} not found"})
        return

    if all(e.paid_date is not None for e in entries):
        _output({"status": "error", "error": f"Invoice {invoice_number} is already paid"})
        return

    first_entry = entries[0]
    client_config = client_config_for(config, first_entry.client)
    if not client_config:
        _output({"status": "error", "error": f"Client '{first_entry.client}' not found in config"})
        return

    # A payment books what the invoice billed, to the entity it was issued
    # under, never a recomputation from today's config. A row from before the
    # split was stored is split now, still summing to its stored total.
    record = get_invoice(data_dir, invoice_number)
    issued_under = record.entity if record is not None else ""
    entity = resolve_invoice_entity(config, issued_under, entries)
    if entity is None:
        _output({"status": "error", "error": (
            f"{invoice_number} was issued under entity '{issued_under}', which is no "
            "longer configured; add it back to record this payment"
        )})
        return
    bank_account = bank or resolve_bank_account(entity, config)
    currency = invoice_currency(record.currency if record is not None else "", entity, config)
    income_lines = dict(record.income_lines) if record is not None else {}
    if not income_lines and record is not None:
        income_lines = invoice_income_lines(entries, config.services, record.total)
    if not income_lines:
        _output({"status": "error", "error": f"No billable items found for {invoice_number}"})
        return

    total = sum(income_lines.values())
    should_post = not no_post and client_config.ledger_posting
    posting = None
    if should_post:
        txn_id = new_txn_id()
        text = create_income_posting(
            invoice_number=invoice_number, client_name=client_config.name,
            income_lines=income_lines, payment_date=parsed_date,
            bank_account=bank_account, currency=currency, txn_id=txn_id,
        )
        posting = (
            resolve_ledger(ledger, ctx.ledgers),
            new_booking(txn_id, _ledger_scope_name(ledger, ctx.ledgers), text,
                        booked_on=date.today()),
        )

    try:
        count, booking, (checked, errors) = record_booked_payment(
            data_dir, record, parsed_date, posting=posting, ledgers=ctx.ledgers,
        )
    except EarlierBooking as e:
        _output({"status": "error", "error": str(e), "bookings": e.bookings})
        return
    except InvoiceIssueBusy as e:
        _output({"status": "error", "error": str(e)})
        return
    if not count:
        _output({"status": "error", "error": f"Invoice {invoice_number} is not open"})
        return
    if not checked:
        _output({
            "status": "error",
            "error": "Ledger validation failed; payment not recorded",
            "validation_errors": errors[:5],
            "file": str(posting[0]),
        })
        return

    result = {
        "status": "ok",
        "invoice_number": invoice_number,
        "client": client_config.name,
        "amount": round(total, 2),
        "payment_date": parsed_date.isoformat(),
        "bank_account": bank_account,
        "booking": booking,
    }
    if booking["status"] == "posted":
        result["file"] = str(posting[0])
    if not should_post:
        result["no_post"] = True
    _output(result)


@invoice.command("create")
@click.argument("client_key")
@click.option("--service", "-s", help="Service key")
@click.option("--qty", "-q", type=float, help="Quantity")
@click.option("--description", help="Line item description")
@click.option(
    "--item", multiple=True,
    help='Manual item: "description" amount [unit=U] [pkwiu=CODE] [ryczalt_rate=RATE] [vat_rate=RATE]',
)
@click.option("--entity", "-e", help="Entity key")
@pass_ctx
def invoice_create(ctx, client_key, service, qty, description, item, entity):
    """Create a manual single invoice.

    Creates work entries on a new invoice and generates a PDF. The invoice is
    visible to 'invoice list' and 'invoice paid'.
    """
    from istota.money.core.invoicing import create_manual_invoice
    from istota.money.core.vat import InvoiceTaxError

    try:
        config, accounting_path, invoice_output_dir = _load_invoicing_config(ctx)
    except click.ClickException as e:
        _output({"status": "error", "error": str(e)})
        return

    lines = []
    if service:
        lines.append({"service": service, "qty": qty, "description": description or ""})
    for item_str in item:
        try:
            lines.append(_parse_manual_item(item_str))
        except ValueError as e:
            _output({"status": "error", "error": str(e)})
            return

    try:
        result = create_manual_invoice(
            config=config, data_dir=_require_data_dir(ctx),
            accounting_path=accounting_path, invoice_output_dir=invoice_output_dir,
            client_key=client_key, lines=lines, entity=entity,
            db_path=ctx.db_path, config_path=ctx.invoicing_config_path,
            user_root=ctx.user_root, nbp="NBP" in ctx.fx_sources,
        )
    except InvoiceTaxError as e:
        _output({"status": "error", "error": e.message, "code": e.code})
        return
    except Exception as e:
        _output({"status": "error", "error": str(e)})
        return

    out = {
        "status": "ok",
        "invoice_number": result["invoice_number"],
        "client": result["client"],
        "total": result["total"],
        "due_date": result["due_date"],
        "file": result["file"],
    }
    if result.get("exempt_limit"):
        out["exempt_limit"] = result["exempt_limit"]
        _publish_exempt_limit(ctx, config, [result])
    matching = _match_after_change(ctx, config)
    if matching:
        out["invoice_matching"] = matching
    _output(out)


def _parse_manual_item(item_str: str) -> dict:
    """One `--item`: `"description" amount`, then optional `unit=`, `pkwiu=`, `ryczalt_rate=`, `vat_rate=`.

    The fields are only read here; `create_manual_invoice` checks them, as it
    does for the web dialog's lines.
    """
    from istota.money.core.invoicing import MANUAL_LINE_TAX_FIELDS

    usage = (
        f'Invalid item format: {item_str}. Use: "description" amount '
        "[unit=U] [pkwiu=CODE] [ryczalt_rate=RATE] [vat_rate=RATE]"
    )
    rest = item_str.rstrip()
    fields: dict[str, str] = {}
    while True:
        head, space, last = rest.rpartition(" ")
        if not space or "=" not in last:
            break
        name, value = last.split("=", 1)
        if name not in MANUAL_LINE_TAX_FIELDS:
            raise ValueError(
                f"Unknown item field '{name}'; one of {', '.join(MANUAL_LINE_TAX_FIELDS)}"
            )
        if name in fields:
            raise ValueError(f"Item field '{name}' given twice: {item_str}")
        fields[name] = value
        rest = head.rstrip()
    parts = rest.rsplit(" ", 1)
    if len(parts) != 2:
        raise ValueError(usage)
    try:
        amount = float(parts[1])
    except ValueError:
        raise ValueError(f"Invalid amount in item: {parts[1]}") from None
    return {"description": parts[0].strip('"').strip("'"), "amount": amount, **fields}


def _exempt_limit_statuses(config, data_dir, today) -> list[dict]:
    """This year's exemption status of every exempt Polish entity, as bell input.

    Best-effort: the daily run's bell is a reminder, and a store it cannot
    read costs the reminder, never the run.
    """
    from istota.money import db
    from istota.money.core import vat
    from istota.money.work import ensure_store

    try:
        with db.get_db(ensure_store(data_dir)) as conn:
            statuses = [
                vat.exempt_limit_status(conn, company, today.year)
                for company in config.companies.values()
            ]
    except Exception:  # noqa: BLE001
        logging.getLogger("istota.money.cli").warning(
            "exemption limit not checked", exc_info=True,
        )
        return []
    return [{"exempt_limit": s.as_dict()} for s in statuses if s is not None]


def _publish_exempt_limit(ctx, config, summaries: list[dict]) -> None:
    """Raise the VAT exemption bell for the newest status each issued invoice carried."""
    from istota.notifications.resolvers import money_vat_limit

    latest = {}
    for summary in summaries:
        status = summary.get("exempt_limit")
        if status:
            latest[(status["entity"], status["year"])] = status
    if latest:
        money_vat_limit.publish(
            ctx.framework_config, ctx.framework_db_path, ctx.active_user, list(latest.values()),
            entity_names={key: company.name for key, company in config.companies.items()},
        )


@invoice.group("review")
def invoice_review():
    """List and decide synced credits that need an invoice."""


@invoice_review.command("list")
@click.option("--all", "show_all", is_flag=True, help="Include decided matches")
@pass_ctx
def invoice_review_list(ctx, show_all):
    from istota.money.invoice_review import list_reviews
    config, _, _ = _load_invoicing_config(ctx)
    conn = _require_db(ctx)
    try:
        rows = list_reviews(conn, config, _require_data_dir(ctx), show_all=show_all)
    finally:
        conn.close()
    _output({"status": "ok", "matches": rows})


@invoice_review.command("settle")
@click.argument("ledger_txn_id")
@click.option("--invoice", "invoice_number", required=True)
@pass_ctx
def invoice_review_settle(ctx, ledger_txn_id, invoice_number):
    from istota.money.invoice_review import settle_payment_review
    config, _, _ = _load_invoicing_config(ctx)
    _require_db(ctx).close()
    try:
        result = settle_payment_review(
            ctx.db_path, _require_data_dir(ctx), config, ledger_txn_id, invoice_number,
        )
    except ValueError as exc:
        result = {"status": "error", "error": str(exc)}
    _output(result)


@invoice_review.command("dismiss")
@click.argument("ledger_txn_id")
@pass_ctx
def invoice_review_dismiss(ctx, ledger_txn_id):
    from istota.money.invoice_review import dismiss_payment_review
    _require_db(ctx).close()
    try:
        result = dismiss_payment_review(ctx.db_path, ledger_txn_id)
    except ValueError as exc:
        result = {"status": "error", "error": str(exc)}
    _output(result)


@invoice.command("match")
@click.argument("invoice_number")
@click.argument("ledger_txn_id", required=False)
@click.option("--tolerance", type=float, default=0.0, show_default=True,
              help="Dollar slack allowed between the credit and the invoice total")
@pass_ctx
def invoice_match(ctx, invoice_number, ledger_txn_id, tolerance):
    """Link an open invoice to the ledger credit that paid it.

    Without LEDGER_TXN_ID, lists the candidate credits: unpaid credits into
    the entity's bank account on or after the issue date, nearest the total
    first. With it, marks the invoice paid on the credit's date and records
    the match, posting nothing to the ledger.
    """
    from istota.money.invoice_review import link_payment, payment_candidates

    error = _tolerance_error(tolerance)
    if error:
        _output({"status": "error", "error": error})
        return
    config, _, _ = _load_invoicing_config(ctx)
    _require_db(ctx).close()
    data_dir = _require_data_dir(ctx)
    try:
        if ledger_txn_id:
            result = link_payment(ctx.db_path, data_dir, config, ctx.ledgers,
                                  invoice_number, ledger_txn_id, tolerance=tolerance)
        else:
            result = payment_candidates(config, data_dir, ctx.db_path, ctx.ledgers,
                                        invoice_number, tolerance=tolerance)
    except (LookupError, ValueError) as exc:
        result = {"status": "error", "error": str(exc)}
    _output(result)


@invoice.command("matches")
@click.option("--invoice", "invoice_number")
@pass_ctx
def invoice_matches(ctx, invoice_number):
    from istota.money.db import list_payment_matches
    conn = _require_db(ctx)
    try:
        rows = [row for row in list_payment_matches(conn, invoice_number=invoice_number)
                if row["status"] in {"settled", "reverted"}]
    finally:
        conn.close()
    _output({"status": "ok", "matches": rows})


@invoice.command("unpaid")
@click.argument("invoice_number")
@pass_ctx
def invoice_unpaid(ctx, invoice_number):
    """Reopen a paid invoice, keeping the invoice number.

    The inverse of ``invoice paid``, and the way back from an auto-match the
    sync got wrong. ``invoice void`` is not that inverse — it clears the
    invoice number too, un-invoicing the work itself.

    The income ``invoice paid`` booked is removed from the ledger. An entry
    that was edited since, or cannot be told for certain to be that booking,
    is left there and named in ``booking``. Run on an invoice already open, it
    tries again to remove a booking an earlier run left.
    """
    from istota.money.core.edit import LedgerLocked
    from istota.money.core.invoicing import InvoiceIssueBusy
    from istota.money.invoice_payment import remembered, reopen_invoice
    from istota.money.work import get_entries_for_invoice

    data_dir = _require_data_dir(ctx)
    entries = get_entries_for_invoice(data_dir, invoice_number)
    if not entries:
        _output({"status": "error", "error": f"Invoice {invoice_number} not found"})
        return
    conn = _require_db(ctx)
    try:
        if all(e.paid_date is None for e in entries) and remembered(conn, invoice_number) is None:
            _output({
                "status": "error",
                "error": f"Invoice {invoice_number} is not marked paid",
            })
            return
        count, booking = reopen_invoice(conn, data_dir, invoice_number, ctx.ledgers)
    except (InvoiceIssueBusy, LedgerLocked) as e:
        _output({"status": "error", "error": str(e)})
        return
    finally:
        conn.close()
    _output({
        "status": "ok",
        "invoice_number": invoice_number,
        "entries_cleared": count,
        "booking": booking,
    })


@invoice.command("void")
@click.argument("invoice_number")
@click.option("--reason", default="", help="Why the invoice was voided")
@click.option("--replaced-by", "replaced_by", default="", metavar="N,N",
              help="Invoices that replace this one, comma-separated")
@click.option("--force", is_flag=True, help="Void even if invoice has been paid")
@click.option("--delete-pdf", is_flag=True, help="Delete the PDF instead of renaming it -VOID")
@pass_ctx
def invoice_void(ctx, invoice_number, reason, replaced_by, force, delete_pdf):
    """Void an invoice and release its work entries.

    The invoice keeps its record, with the reason and its replacements, and
    stays in 'invoice list' as voided. Its entries can be invoiced again. The
    PDF is renamed to ...-VOID.pdf, or deleted with --delete-pdf. The income a
    recorded payment booked is undone as 'invoice unpaid' undoes it.
    """
    from istota.money.core.invoicing import void_invoice_with_cleanup

    data_dir = _require_data_dir(ctx)
    try:
        config, _, invoice_output_dir = _load_invoicing_config(ctx)
    except click.ClickException:
        config, invoice_output_dir = None, None

    try:
        with _invoice_output_tree(ctx, config) as tree:
            voided = void_invoice_with_cleanup(
                data_dir, invoice_number, invoice_output_dir=invoice_output_dir,
                reason=reason, replaced_by=replaced_by.split(","), force=force,
                delete_pdf=delete_pdf, output_tree=tree, ledgers=ctx.ledgers,
            )
    except Exception as e:
        _output({"status": "error", "error": str(e)})
        return

    count = voided["entries_voided"]
    _output({
        "status": "ok",
        **voided,
        "message": f"Voided invoice {invoice_number} ({count} work entries released)",
    })


@invoice.command("record-void")
@click.argument("invoice_number")
@click.option("--client", "client_key", required=True, help="Client key")
@click.option("--date", "issue_date", required=True, type=click.DateTime(formats=["%Y-%m-%d"]),
              help="Date the invoice was issued (YYYY-MM-DD)")
@click.option("--total", required=True, type=float, help="Invoice total")
@click.option("--voided-on", "voided_on", required=True, type=click.DateTime(formats=["%Y-%m-%d"]),
              help="Date it was voided (YYYY-MM-DD)")
@click.option("--entity", "-e", default="", help="Entity key (default: the client's)")
@click.option("--reason", default="", help="Why the invoice was voided")
@click.option("--replaced-by", "replaced_by", default="", metavar="N,N",
              help="Invoices that replace this one, comma-separated")
@click.option("--was-paid", is_flag=True, help="It had been paid before it was voided")
@pass_ctx
def invoice_record_void(ctx, invoice_number, client_key, issue_date, total, voided_on,
                        entity, reason, replaced_by, was_paid):
    """Record a past invoice number that was voided with no record kept.

    For a gap in the numbering left by a void from before voids were
    recorded. It is written already voided and covers no work entries; a PDF
    still on disk is renamed to ...-VOID.pdf.
    """
    from istota.money.core.invoicing import (
        format_invoice_number, parse_invoice_number, record_past_void,
    )

    from istota.money.work import get_invoice

    # A number the store already holds is taken as written, so it is refused
    # as existing rather than read as INV-<n> (a series number has slashes).
    if get_invoice(_require_data_dir(ctx), invoice_number) is not None:
        wanted = invoice_number
    else:
        number = parse_invoice_number(invoice_number)
        if number is None and invoice_number.strip().isdigit():
            number = int(invoice_number)
        if number is None:
            _output({"status": "error", "error": f"Invalid invoice number: {invoice_number}"})
            return
        wanted = format_invoice_number(number)
    try:
        config, _, invoice_output_dir = _load_invoicing_config(ctx)
        with _invoice_output_tree(ctx, config) as tree:
            recorded = record_past_void(
                config, _require_data_dir(ctx), wanted,
                invoice_output_dir=invoice_output_dir, client_key=client_key,
                issue_date=issue_date.date(), total=total, voided_on=voided_on.date(),
                entity=entity, reason=reason, replaced_by=replaced_by.split(","),
                was_paid=was_paid, output_tree=tree,
            )
    except Exception as e:
        _output({"status": "error", "error": str(e)})
        return
    _output({"status": "ok", **recorded,
             "message": f"Recorded {recorded['invoice_number']} as voided"})


def _apply_monarch_status(out: dict, monarch_result: dict | None) -> None:
    """Roll up nested Monarch sync errors to the outer envelope.

    The scheduler's JSON-error envelope detector (see
    `scheduler._execute_command_task`) only fires on top-level
    `status == "error"`. Without this rollup a broken Monarch sync would
    nest its error under `out["monarch"]` and the task would silently
    succeed. We promote a hard error if the sync itself failed, or a
    `partial_error` if any individual profile failed.
    """
    if monarch_result is None:
        return
    if monarch_result.get("status") == "error":
        out["status"] = "error"
        out["error"] = f"monarch sync failed: {monarch_result.get('error', 'unknown error')}"
        return
    profiles = monarch_result.get("profiles") or []
    failed = [p for p in profiles if isinstance(p, dict) and p.get("status") == "error"]
    if failed:
        out["status"] = "partial_error"
        names = ", ".join(p.get("name") or p.get("ledger") or "?" for p in failed)
        out["monarch_errors"] = f"{len(failed)} profile(s) failed: {names}"


def _sweep_import_staging(ctx) -> int | None:
    """Delete staged import batches and unstaged statement conversions older
    than a day, and answer how many; None when there is no DB.

    The user's answered classifier and conversion requests older than a day
    go too, from the framework database. A failure is logged and skipped, so
    it never stops the invoice half.
    """
    import sqlite3

    from istota.money import classify_requests, convert_requests
    from istota.money.core import intake
    from istota.money.core.conversion import store as conversion_store

    framework = ctx.framework_config
    if framework is not None and getattr(framework, "db_path", None) and ctx.active_user:
        for requests, event in (
            (classify_requests, "money_classify_sweep_failed"),
            (convert_requests, "money_convert_sweep_failed"),
        ):
            try:
                requests.sweep_answered(framework, ctx.active_user)
            except sqlite3.Error as exc:
                logging.getLogger("istota.money.cli").warning(
                    "%s error=%s", event, type(exc).__name__,
                )

    conn = _get_db_conn(ctx)
    if conn is None:
        return None
    try:
        swept = intake.sweep_stale_batches(conn)
        return swept + conversion_store.sweep_stale_conversions(conn)
    except sqlite3.Error as exc:
        logging.getLogger("istota.money.cli").warning(
            "money_intake_sweep_failed error=%s", type(exc).__name__,
        )
        return None
    finally:
        conn.close()


def _attach_fx(out: dict, fx_result: dict | None) -> None:
    """The FX step's answer under ``fx``; a failed one marks the run partial, never failed."""
    if fx_result is None:
        return
    out["fx"] = fx_result
    if fx_result.get("status") in ("error", "partial_error") and out.get("status") == "ok":
        out["status"] = "partial_error"


def _attach_sweep(out: dict, swept: int | None) -> None:
    if swept:
        out["import_staging_swept"] = swept


def _run_fx_sync(ctx: Context, *, backfill_days: int | None = None) -> dict:
    """Fetch the exchange rates the user's ledgers need and write their prices.

    Never raises: a failure is the answer's ``status: error``, so the daily
    run still does its invoicing. Fetch errors are in ``errors`` and in one
    bell row per source per day.
    """
    from datetime import date

    from istota.money import config_store
    from istota.money.core import fx

    if not ctx.fx_sources:
        return {"status": "skipped", "reason": "[money] fx_sources is empty"}
    if ctx.db_path is None:
        return {"status": "error", "error": "No database configured"}
    today = date.today()
    conn = None
    try:
        import_accounts = config_store.list_import_accounts(ctx.db_path)
        entity_currencies = fx.pl_billing_currencies(
            config_store.load_invoicing(ctx.db_path), import_accounts,
        )
        conn = _require_db(ctx)
        out = fx.run_sync(
            conn, ledgers=ctx.ledgers, fx_sources=ctx.fx_sources,
            import_accounts=import_accounts, today=today,
            backfill_days=backfill_days,
            entity_currencies=entity_currencies,
        )
    except Exception as exc:  # noqa: BLE001 - the FX step never stops the run
        logging.getLogger("istota.money.cli").warning("fx sync failed", exc_info=True)
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    finally:
        if conn is not None:
            conn.close()
    failed_files = any("error" in f for f in out["price_files"])
    failed_includes = any(i.get("errors") for i in out["includes"])
    out["status"] = (
        "partial_error"
        if out["errors"] or failed_files or failed_includes or out.get("ledger_errors")
        else "ok"
    )
    if out["errors"]:
        from istota.notifications.resolvers import money_fx

        money_fx.publish(
            ctx.framework_config, ctx.framework_db_path, ctx.active_user,
            errors=out["errors"], day=today.isoformat(),
        )
    return out


@cli.command("revenue-register")
@click.option("--entity", "-e", required=True, help="Entity key (jurisdiction PL)")
@click.option("--year", "-y", type=click.IntRange(2000, 2999), default=None,
              help="Tax year (default: this year)")
@click.option("--format", "fmt", type=click.Choice(["json", "table", "csv"]), default="json",
              show_default=True, help="csv is JPK_EWP's column order")
@pass_ctx
def revenue_register(ctx, entity, year, fmt):
    """The ryczałt revenue register (ewidencja przychodów) of a Polish entity.

    Derived from its invoices on each read, at the NBP rate of the last
    working day before each revenue date, and split by ryczałt rate.
    """
    from datetime import date

    from istota.money import db
    from istota.money.core import revenue_register as register
    from istota.money.work import ensure_store

    try:
        config, _accounting_path, _output_dir = _load_invoicing_config(ctx)
    except click.ClickException as e:
        _output({"status": "error", "error": str(e)})
        return
    year = year or date.today().year
    data_dir = _require_data_dir(ctx)
    try:
        register.register_entity(config, entity)
    except KeyError:
        _output({"status": "error", "error": f"Unknown entity: {entity}"})
        return
    except ValueError as e:
        _output({"status": "error", "error": str(e)})
        return
    nbp = "NBP" in ctx.fx_sources
    with db.get_db(ensure_store(data_dir)) as conn:
        if fmt == "csv":
            rows = register.register_for(conn, config, entity, year, nbp=nbp)
            click.echo(register.register_csv(rows), nl=False)
            return
        view = register.register_view(conn, config, entity, year, nbp=nbp)
    if fmt == "table":
        click.echo(_register_table(view))
        return
    _output({"status": "ok", **view})


def _register_table(view: dict) -> str:
    lines = [f"Revenue register {view['year']}: {view['entity_name']} ({view['entity']})"]
    header = f"{'Lp':>3}  {'Revenue':10}  {'Document':16}  {'Amount':>14}  {'PLN':>12}  Rates"
    lines += [header, "-" * len(header)]
    for row in view["rows"]:
        rates = ", ".join(f"{k}%: {v}" if k != "?" else f"?: {v}" for k, v in row["by_rate"].items())
        lines.append(
            f"{row['lp']:>3}  {row['revenue_date']:10}  {row['document'][:16]:16}  "
            f"{row['amount'] + ' ' + row['currency']:>14}  {row['amount_pln'] or '-':>12}  {rates}"
            + (f"  [{row['note']}]" if row["note"] else "")
        )
    totals = view["totals"]
    lines.append("")
    for key, value in totals["by_rate"].items():
        lines.append(f"{key + '%' if key != '?' else 'no rate':>8}: {value} PLN")
    lines.append(f"{'total':>8}: {totals['total']} PLN")
    limit = view.get("exempt_limit")
    if limit:
        lines.append(
            f"VAT exemption: {limit['used']} of {limit['limit']} PLN used "
            f"({limit['percent']}%)"
        )
    return "\n".join(lines)


@cli.group("fx")
def fx_group():
    """Exchange rates from NBP and the ECB, stored as published."""


@fx_group.command("sync")
@click.option("--backfill-days", type=click.IntRange(1, 366), default=None,
              help="Fetch at least this many days back, whatever is stored already "
                   "(default: what the ledgers' postings need and was not fetched yet)")
@pass_ctx
def fx_sync(ctx, backfill_days):
    """Fetch the rates the ledgers need, append them to fx-prices.beancount,
    and include that file in each ledger that holds a foreign currency."""
    out = _run_fx_sync(ctx, backfill_days=backfill_days)
    _output(out)


@fx_group.command("show")
@click.option("--source", type=click.Choice(["NBP", "ECB"], case_sensitive=False),
              default="ECB", show_default=True)
@click.option("--currency", help="The foreign currency, e.g. USD (default: every stored one)")
@click.option("--date", "day", help="YYYY-MM-DD: the rate on or before it, and the one before it")
@pass_ctx
def fx_show(ctx, source, currency, day):
    """Show stored rates. Reads the store only; fetches nothing."""
    from datetime import date

    from istota.money.core import fx
    from istota.money.core.importers.base import read_currency

    source = source.upper()
    codes: list[str] | None = None
    if currency:
        code = read_currency(currency)
        if not code or code == fx.QUOTE_CURRENCY[source]:
            _output({"status": "error", "error": f"{source} quotes no rate for {currency!r}"})
            return
        codes = [code]
    when = None
    if day:
        try:
            when = date.fromisoformat(day)
        except ValueError:
            _output({"status": "error", "error": "--date is YYYY-MM-DD"})
            return
    conn = _require_db(ctx)
    try:
        if codes is None:
            column = "base" if source == "NBP" else "quote"
            codes = sorted({getattr(r, column) for r in fx.stored_rates(conn, source=source)})
        rates = []
        for code in codes:
            base, quote = fx.pair_for(source, code)
            if when is None:
                latest = fx.rate_on_or_before(conn, source, base, quote, date.max)
                rates.append({"currency": code, "latest": latest.as_dict() if latest else None})
                continue
            on = fx.rate_on_or_before(conn, source, base, quote, when)
            before = fx.rate_before(conn, source, base, quote, when, fetch=False)
            rates.append({
                "currency": code,
                "on_or_before": on.as_dict() if on else None,
                "before": before.as_dict() if before else None,
            })
    finally:
        conn.close()
    _output({"status": "ok", "source": source, "date": day, "rates": rates})


@cli.command("run-scheduled")
@click.option("--dry-run", is_flag=True, help="Preview without generating files")
@click.option("--skip-monarch", is_flag=True, help="Skip the monarch sync step")
@click.option("--skip-fx", is_flag=True, help="Skip the exchange-rate sync step")
@click.option("--match-invoices/--no-match-invoices", default=True,
              help="Mark an open invoice paid when a synced credit uniquely fits it")
@click.option("--tolerance", type=float, default=0.0, show_default=True,
              help="Dollar slack allowed between a credit and an invoice total")
@pass_ctx
def run_scheduled(ctx, dry_run, skip_monarch, skip_fx, match_invoices, tolerance):
    """Run periodic money tasks: monarch sync (if configured), exchange rates, invoice schedule check.

    It also deletes staged transaction imports older than a day, except on
    ``--dry-run``.

    Meant to be called periodically by cron. The monarch sync runs first
    when Monarch is configured: a legacy profile in the DB, or a Monarch
    session for a user on the store. The invoice scheduler checks each
    client's invoicing schedule and generates invoices when due. Either
    half is optional — users with only one feature configured get only
    that step.

    The exchange-rate sync runs between them (not on ``--dry-run`` or with
    ``--skip-fx``), so an invoice issued today finds today's rates. Its
    failures go in ``fx`` and the bell and never stop the invoicing.

    This is the unattended path, so it carries the same auto-matching
    controls as ``sync-monarch``: ``--no-match-invoices`` turns off marking
    invoices paid without also skipping the ledger sync, which is what
    ``--skip-monarch`` would do.
    """
    from istota.money import config_store
    from istota.money.core.invoicing import (
        InvoiceRecordError, InvoicesRefused, check_scheduled_invoices,
        generate_invoices_for_period, settle_empty_month,
    )
    from istota.money.invoice_notices import overdue_due, reminders_due

    error = _tolerance_error(tolerance)
    if error:
        _output({"status": "error", "error": error})
        return

    swept = None if dry_run else _sweep_import_staging(ctx)

    monarch_result: dict | None = None
    # A switched user's profiles are kept but may be deleted; the store sync
    # does not need them, only a Monarch session to fetch with.
    if not skip_monarch and ctx.db_path and (
        config_store.has_monarch_data(ctx.db_path)
        or (
            config_store.monarch_intake_mode(ctx.db_path) == "store"
            and _monarch_session_present(ctx)
        )
    ):
        monarch_result = _run_monarch_sync(
            ctx, dry_run=dry_run, ledger=None,
            match_invoices=match_invoices, tolerance=tolerance, deliver_reviews=True,
        )

    fx_result = None if (dry_run or skip_fx) else _run_fx_sync(ctx)

    try:
        config, accounting_path, invoice_output_dir = _load_invoicing_config(ctx)
    except click.ClickException:
        # No invoicing config — return whatever monarch did (if anything)
        out = {"status": "ok", "message": "No invoicing config; nothing to schedule"}
        if monarch_result is not None:
            out["monarch"] = monarch_result
        _apply_monarch_status(out, monarch_result)
        _attach_fx(out, fx_result)
        _attach_sweep(out, swept)
        _output(out)
        return

    data_dir = _require_data_dir(ctx)
    db_conn = _require_db(ctx)
    today = date.today()

    try:
        due_clients = check_scheduled_invoices(
            config, db_conn, today=today, data_dir=data_dir,
        )
        all_results = []
        failed = []
        for client_key in due_clients:
            # One client's failure must not cost the others their invoices,
            # and it goes in the bell, not only in a log line (ISSUE-1310).
            try:
                results = generate_invoices_for_period(
                    config=config, config_path=ctx.invoicing_config_path,
                    accounting_path=accounting_path, data_dir=data_dir,
                    client_filter=client_key, dry_run=dry_run,
                    invoice_output_dir=invoice_output_dir,
                    db_path=ctx.db_path, record_schedule=True, user_root=ctx.user_root,
                    nbp="NBP" in ctx.fx_sources,
                )
                if not results and not dry_run:
                    settle_empty_month(data_dir, client_key, today)
            except Exception as exc:
                logging.getLogger("istota.money.cli").warning(
                    "scheduled invoice generation failed for %s", client_key, exc_info=True,
                )
                # Invoices recorded before the failure are issued; they are
                # reported like any other.
                issued = exc.issued if isinstance(exc, (InvoiceRecordError, InvoicesRefused)) else []
                all_results.extend(issued)
                # A tax refusal's message is already written for the user.
                reason = str(exc) if isinstance(exc, InvoicesRefused) else f"{type(exc).__name__}: {exc}"
                failed.append((client_key, reason, bool(issued)))
                continue
            all_results.extend(results)
        for invoice_result in all_results:
            for web_only in ("entry_uids", "entry_descriptions"):
                invoice_result.pop(web_only, None)

        reminders = overdue = closed = []
        notice_errors = []
        if not dry_run:
            # The notices are read from the work store; one it cannot read
            # costs the notices, reported below, never the run.
            for kind, find in (("reminders", reminders_due), ("overdue", overdue_due)):
                try:
                    found = find(config, db_conn, data_dir, today)
                except Exception as exc:
                    logging.getLogger("istota.money.cli").warning(
                        "scheduled invoice %s not checked", kind, exc_info=True,
                    )
                    notice_errors.append(f"{kind}: {type(exc).__name__}: {exc}")
                    continue
                if kind == "reminders":
                    reminders = found
                else:
                    overdue, closed = found
            _publish_schedule_notices(
                ctx, config, db_conn, today, generated=all_results, failed=failed,
                reminders=reminders, overdue=overdue, closed=closed,
            )
            _publish_exempt_limit(ctx, config, _exempt_limit_statuses(config, data_dir, today))

        if not due_clients:
            out = {
                "status": "ok",
                "message": "No scheduled invoices due",
                "clients_checked": len(
                    [c for c in config.clients.values() if c.schedule == "monthly"]
                ),
            }
        else:
            out = {
                "status": "ok",
                "dry_run": dry_run,
                "clients_due": due_clients,
                "invoice_count": len(all_results),
                "total": round(sum(r["total"] for r in all_results), 2),
                "invoices": all_results,
            }
        if reminders:
            out["reminders"] = [
                {"client": r.client_key, "generates_on": r.generates_on.isoformat(),
                 "entries": r.entry_count, "total": r.total}
                for r in reminders
            ]
        if overdue:
            out["overdue"] = [o.number for o in overdue]
        if notice_errors:
            out["notice_errors"] = notice_errors
        if all_results and match_invoices and not dry_run:
            matching = _match_after_change(ctx, config, tolerance=tolerance,
                                           deliver_reviews=True)
            if matching:
                out["invoice_matching"] = matching
        if monarch_result is not None:
            out["monarch"] = monarch_result
        _apply_monarch_status(out, monarch_result)
        if failed:
            out["generation_errors"] = [{"client": c, "error": e} for c, e, _ in failed]
            if out["status"] != "error":
                out["status"] = "partial_error" if all_results else "error"
                if out["status"] == "error":
                    out["error"] = f"invoice generation failed for {len(failed)} client(s)"
        # The scheduler reads only the top-level status, as for Monarch.
        if notice_errors and out["status"] == "ok":
            out["status"] = "partial_error"
        _attach_fx(out, fx_result)
        _attach_sweep(out, swept)
        _output(out)
    finally:
        db_conn.close()


def _publish_schedule_notices(ctx, config, db_conn, today, *, generated, failed,
                              reminders, overdue, closed) -> None:
    """Write the run's bell rows, then record the reminders and overdue
    notices that were written, so each fires once."""
    from istota.money import db
    from istota.notifications.resolvers import invoice_schedule

    # The overdue sweep's deletes hold the money write lock; publishing
    # delivers over the network, so they commit first.
    db_conn.commit()
    failures = [
        invoice_schedule.Failure(
            key, config.clients[key].name if key in config.clients else key, error, issued,
        )
        for key, error, issued in failed
    ]
    written = invoice_schedule.publish(
        ctx.framework_config, ctx.framework_db_path, ctx.active_user,
        generated=generated, failed=failures, reminders=reminders, overdue=overdue,
        closed=closed, month=today.isoformat()[:7],
    )
    if written is None:
        return
    for client_key in written["reminder"]:
        db.set_invoice_schedule_reminder(db_conn, client_key)
    for number in written["overdue"]:
        db.mark_invoice_overdue_notified(db_conn, number)
    db_conn.commit()


# =============================================================================
# Portfolio commands (positions snapshots)
# =============================================================================


@cli.group("portfolio")
def portfolio_group():
    """Portfolio positions snapshots (Fidelity CSV imports)."""


@portfolio_group.command("import")
@click.argument("file", type=click.Path(exists=True))
@click.option("--source", "-s", "source_name",
              help="Import source name (auto-detected when omitted)")
@click.option("--dry-run", is_flag=True, help="Parse and preview without writing")
@click.option("--replace", "replace_id", type=int,
              help="Delete this snapshot id before importing (same-day replace)")
@pass_ctx
def portfolio_import(ctx, file, source_name, dry_run, replace_id):
    """Import a positions CSV (Fidelity export or fina history file)."""
    from istota.money import portfolio
    from istota.money.core.importers import parse_positions_file
    from istota.money.core.importers.positions_base import PositionParseError

    try:
        snapshots = parse_positions_file(Path(file), source_name)
    except PositionParseError as exc:
        _output({"status": "error", "error": str(exc)})
        return

    if dry_run:
        _output({
            "status": "ok",
            "dry_run": True,
            "snapshots": [
                {
                    "exported_at": s.exported_at.isoformat(),
                    "exported_at_estimated": s.exported_at_estimated,
                    "source": s.source,
                    "position_count": len(s.rows),
                    "total_value": round(
                        sum(r.value for r in s.rows if r.value is not None), 2
                    ),
                    "warnings": s.warnings,
                }
                for s in snapshots
            ],
        })
        return

    from istota.money import portfolio_autoclass

    conn = _require_db(ctx)
    try:
        if replace_id is not None:
            portfolio.delete_snapshot(conn, replace_id)
        results = [
            portfolio.insert_snapshot(conn, s, source_file=Path(file).name)
            for s in snapshots
        ]
        # Auto-classify new symbols (ticker lookup, then description
        # heuristics). One pass across every snapshot the file produced, so
        # the lookup budget is spent once per import rather than once per
        # export date. Fail-soft — a lookup outage leaves symbols reported in
        # unclassified_symbols and never fails an import that has committed.
        for r in results:
            if r["status"] == "ok":
                r.setdefault("auto_classified", [])
        if any(
            r["status"] == "ok" and r.get("unclassified_symbols") for r in results
        ):
            try:
                auto = portfolio_autoclass.auto_classify_snapshots(
                    conn, snapshots,
                    allow_lookups=_autoclass_lookup_enabled(ctx),
                )
                portfolio_autoclass.apply_auto_results(results, auto)
            except Exception:
                logging.getLogger("istota.money.cli").warning(
                    "portfolio auto-classification failed", exc_info=True,
                )
    finally:
        conn.close()

    if len(results) == 1:
        _output(results[0])
    else:
        _output({
            "status": "ok",
            "imported": sum(1 for r in results if r["status"] == "ok"),
            "duplicates": sum(1 for r in results if r["status"] == "duplicate"),
            # Hoisted: anything living only inside a per-snapshot result is
            # invisible to a caller reading the top level.
            **portfolio_autoclass.summarize_auto_results(results),
            "results": results,
        })


@portfolio_group.command("snapshots")
@pass_ctx
def portfolio_snapshots(ctx):
    """List imported snapshots (read-time totals over non-excluded accounts)."""
    from istota.money import portfolio

    conn = _require_db(ctx)
    try:
        _output({"status": "ok", "snapshots": portfolio.list_snapshots(conn)})
    finally:
        conn.close()


@portfolio_group.command("summary")
@click.option("--snapshot", "snapshot_id", type=int, help="Snapshot id (default: latest)")
@click.option("--group", "-g", help="Filter by account group")
@pass_ctx
def portfolio_summary(ctx, snapshot_id, group):
    """Current-state summary: totals, allocation, aggregated holdings."""
    from istota.money import portfolio

    conn = _require_db(ctx)
    try:
        if snapshot_id is None:
            snaps = portfolio.list_snapshots(conn)
            if not snaps:
                _output({"status": "error", "error": "No snapshots imported yet"})
                return
            snapshot_id = snaps[0]["id"]
        summary = portfolio.snapshot_summary(conn, snapshot_id, group=group)
        if summary is None:
            _output({"status": "error", "error": f"No snapshot with id {snapshot_id}"})
            return
        _output({"status": "ok", "summary": summary})
    finally:
        conn.close()


@portfolio_group.command("history")
@click.option("--group-by", "group_by",
              type=click.Choice(["total", "group", "account_type", "asset_class"]),
              default="total", help="Stack the series by this dimension")
@click.option("--group", "-g", help="Filter by account group")
@pass_ctx
def portfolio_history(ctx, group_by, group):
    """Per-snapshot value totals over time."""
    from istota.money import portfolio

    conn = _require_db(ctx)
    try:
        result = portfolio.history_series(conn, group_by=group_by, group=group)
        _output({"status": "ok", **result})
    finally:
        conn.close()


@portfolio_group.command("diff")
@click.argument("older", type=int)
@click.argument("newer", type=int)
@pass_ctx
def portfolio_diff(ctx, older, newer):
    """Positions opened/closed/changed between two snapshots."""
    from istota.money import portfolio

    conn = _require_db(ctx)
    try:
        diff = portfolio.snapshot_diff(conn, older, newer)
        if diff is None:
            _output({"status": "error", "error": "One or both snapshot ids not found"})
            return
        _output({"status": "ok", "diff": diff})
    finally:
        conn.close()


@portfolio_group.command("symbol")
@click.argument("symbol")
@pass_ctx
def portfolio_symbol(ctx, symbol):
    """Quantity/price/value per snapshot for one symbol."""
    from istota.money import portfolio

    conn = _require_db(ctx)
    try:
        _output({"status": "ok", "history": portfolio.symbol_history(conn, symbol)})
    finally:
        conn.close()


@portfolio_group.command("delete-snapshot")
@click.argument("snapshot_id", type=int)
@click.option("--confirmed", is_flag=True, help="Required: this is a hard delete")
@pass_ctx
def portfolio_delete_snapshot(ctx, snapshot_id, confirmed):
    """Hard-delete one snapshot and its position rows."""
    from istota.money import portfolio

    if not confirmed:
        _output({
            "status": "error",
            "error": "Deleting a snapshot is irreversible; re-run with --confirmed",
        })
        return
    conn = _require_db(ctx)
    try:
        if portfolio.delete_snapshot(conn, snapshot_id):
            _output({"status": "ok", "deleted": snapshot_id})
        else:
            _output({"status": "error", "error": f"No snapshot with id {snapshot_id}"})
    finally:
        conn.close()


@portfolio_group.command("accounts")
@click.option("--set-group", "set_group", type=(int, str), default=None,
              help="Set an account's group label: ID GROUP (an owner, a purpose — any grouping)")
@click.option("--set-type", "set_type", type=(int, str), default=None,
              help="Set an account's type: ID TYPE (retirement/trading/cash/taxable or free text)")
@click.option("--exclude", "exclude_id", type=int, default=None,
              help="Exclude an account from all summaries and charts")
@click.option("--include", "include_id", type=int, default=None,
              help="Re-include a previously excluded account")
@pass_ctx
def portfolio_accounts(ctx, set_group, set_type, exclude_id, include_id):
    """List the account registry, or update one row via the options."""
    from dataclasses import asdict

    from istota.money import portfolio

    mutations: list[tuple[int, dict]] = []
    if set_group:
        mutations.append((set_group[0], {"group": set_group[1]}))
    if set_type:
        mutations.append((set_type[0], {"account_type": set_type[1]}))
    if exclude_id is not None:
        mutations.append((exclude_id, {"excluded": True}))
    if include_id is not None:
        mutations.append((include_id, {"excluded": False}))

    conn = _require_db(ctx)
    try:
        for account_id, kwargs in mutations:
            if not portfolio.update_account(conn, account_id, **kwargs):
                _output({"status": "error", "error": f"No account with id {account_id}"})
                return
        _output({
            "status": "ok",
            "updated": bool(mutations),
            "accounts": [asdict(a) for a in portfolio.list_accounts(conn)],
        })
    finally:
        conn.close()


@portfolio_group.command("classifications")
@pass_ctx
def portfolio_classifications(ctx):
    """List explicit symbol classifications (the seeded map plus user edits)."""
    from dataclasses import asdict

    from istota.money import portfolio

    conn = _require_db(ctx)
    try:
        _output({
            "status": "ok",
            "classifications": [
                asdict(c) for c in portfolio.list_classifications(conn)
            ],
        })
    finally:
        conn.close()


@portfolio_group.command("classify")
@click.argument("symbol")
@click.option("--asset-class", "asset_class", required=True)
@click.option("--sub-class", "sub_class", default="")
@click.option("--geography", default="")
@pass_ctx
def portfolio_classify(ctx, symbol, asset_class, sub_class, geography):
    """Set a symbol's classification (applies to all history at read time)."""
    from istota.money import portfolio

    conn = _require_db(ctx)
    try:
        try:
            norm = portfolio.set_classification(
                conn, symbol,
                asset_class=asset_class, sub_class=sub_class, geography=geography,
            )
        except ValueError as exc:
            _output({"status": "error", "error": str(exc)})
            return
        _output({"status": "ok", "symbol": norm})
    finally:
        conn.close()


@portfolio_group.command("autoclass")
@pass_ctx
def portfolio_autoclass_cmd(ctx):
    """Auto-classify every imported symbol that resolves to Unclassified.

    Ticker metadata lookup first, offline description heuristics second;
    writes source='auto' rows and never touches an existing classification.
    """
    from istota.money import portfolio_autoclass

    conn = _require_db(ctx)
    try:
        candidates = portfolio_autoclass.candidates_from_positions(conn)
        result = portfolio_autoclass.auto_classify_symbols(
            conn, candidates, allow_lookups=_autoclass_lookup_enabled(ctx),
        )
    finally:
        conn.close()
    _output({"status": "ok", **result})


@portfolio_group.command("unclassify")
@click.argument("symbol")
@pass_ctx
def portfolio_unclassify(ctx, symbol):
    """Remove a symbol's explicit classification (fallback rules apply again)."""
    from istota.money import portfolio

    conn = _require_db(ctx)
    try:
        if portfolio.delete_classification(conn, symbol):
            _output({"status": "ok", "symbol": portfolio.normalize_symbol(symbol)})
        else:
            _output({
                "status": "error",
                "error": f"No classification for {portfolio.normalize_symbol(symbol)}",
            })
    finally:
        conn.close()


if __name__ == "__main__":
    cli()
