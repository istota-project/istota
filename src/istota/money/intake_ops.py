"""The transaction import as the web routes, the CLI and the skill call it.

`core/intake.py` takes a connection and the user's config as plain data and
knows nothing about who is asking. This module is the one place a surface
goes through: it loads that config from a `UserContext` (before any write
transaction, since the config store opens its own connection to the same
file), holds the import lock around commit, undo and retry (a staged batch is
discarded without it), applies the account
mappings a commit carries, queues the classifier when `[money] classifier` is
on, and shapes what each call answers. The three surfaces then differ only in
how they read their input and print the result.

Nothing here logs a description, payee, amount or account string.
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

from istota.money import config_store
from istota.money.core import intake, splits, tag_rename
from istota.money.core.categories import category_label, validate_tag_name, with_field
from istota.money.core.conversion.result import ConversionError
from istota.money.db import get_db

logger = logging.getLogger(__name__)

DEFAULT_SOURCE = "fidelity-fullview-csv"
MAPPING_FIELDS = (
    "source_account", "label", "starts_on", "ends_on", "monarch_account", "enabled", "ledgers",
    "replaces",
)


class ImportBusy(RuntimeError):
    """Another commit or undo is running against this user's money database."""


@contextmanager
def import_lock(db_path: Path | str):
    """A non-blocking lock per money database, held across processes.

    The web process, the operator CLI and the skill each commit, so the lock
    is a `flock` on a file beside the database rather than a thread lock.
    Raises `ImportBusy` when another holder has it.
    """
    lock_path = Path(str(db_path) + ".import.lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ImportBusy("another import is running for this user") from None
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def ledger_keys(ctx) -> list[str]:
    """The user's ledgers, lowercased, in their order (archived last)."""
    ordered = config_store.order_ledgers(ctx.db_path, ctx.ledgers)
    return [entry["name"].lower() for entry in ordered]


def load_rules(db_path) -> list:
    """Every enabled v2 rule a stored row can meet, in evaluation order.

    Raises `config_store.RulesNotMigratedError` before the v2 migration: the
    intake classifies with v2 rules only.
    """
    from istota.money.core.transactions import load_import_rules

    by_id: dict[int, Any] = {}
    for source in intake.INTAKE_SOURCES:
        loaded, _dropped = load_import_rules(db_path, "", source)
        for compiled in loaded.rules:
            by_id.setdefault(compiled.id, compiled)
    return sorted(by_id.values(), key=lambda c: (c.rule.priority, c.id))


def load_config(ctx, *, rules: bool = True) -> dict:
    """What the intake functions take, read from the config store."""
    config = {
        "ledgers": list(ctx.ledgers),
        "routes": config_store.list_ledger_settings(ctx.db_path),
        "accounts": config_store.list_import_accounts(ctx.db_path),
        "categories": config_store.load_categories(ctx.db_path),
    }
    if rules:
        config["rules"] = load_rules(ctx.db_path)
    return config


def _booking_config(config: dict) -> dict:
    return {key: config[key] for key in ("ledgers", "routes", "accounts", "categories")}


def classifier_on(framework_config) -> bool:
    if framework_config is None:
        return False
    settings = getattr(framework_config, "money", None)
    return bool(getattr(settings, "classifier", False))


def queue_classifier(framework_config, user_id: str | None, batch_ids: Iterable[int]) -> bool:
    """Queue the model pass for each batch; True when any request was queued.

    Nothing is queued with the classifier off or no user. A failure is
    logged, never raised: the rows are stored and booked without the pass.
    """
    from istota.money import classify_requests

    batch_ids = sorted(set(batch_ids))
    if not batch_ids or not classifier_on(framework_config) or not user_id:
        return False
    queued = False
    for batch_id in batch_ids:
        try:
            if classify_requests.queue_classification(
                framework_config, user_id, batch_id,
            ) is not None:
                queued = True
        except Exception:  # noqa: BLE001 - the rows are complete without the pass
            logger.warning("money_import_classifier_queue_failed batch=%s", batch_id, exc_info=True)
    return queued


# -----------------------------------------------------------------------------
# Views
# -----------------------------------------------------------------------------


def preview_view(preview: intake.Preview) -> dict:
    return asdict(preview)


_SUMMARY_KEYS = (
    "batch_id", "source", "filename", "title", "previously_imported_at", "counts",
    "unmapped_accounts", "not_imported", "out_of_range", "overlaps", "parse_errors", "notices",
    "conversion",
)


def preview_summary(preview: dict, *, rows: int = 0, offset: int = 0) -> dict:
    """A preview without its row list, or with one page of it: what a terminal
    or a chat reply can carry.

    With `rows`, the page is `rows` rows from `offset` in the preview's own
    order (the file's), beside `total`, `offset` and `limit`, so a caller can
    page through every staged row.
    """
    out = {key: preview[key] for key in _SUMMARY_KEYS}
    if rows:
        limit, offset = intake.page_bounds(rows, offset)
        out["rows"] = preview["rows"][offset:offset + limit]
        out["total"] = len(preview["rows"])
        out["offset"] = offset
        out["limit"] = limit
    return out


def batch_answer(ctx, batch_id: int) -> dict:
    """`{"batch", "preview"}`: the preview for a staged batch, else null."""
    config = load_config(ctx)
    with get_db(ctx.db_path) as conn:
        batch = intake.batch_status(conn, batch_id)
        preview = None
        if batch["state"] == "staged":
            preview = preview_view(intake.preview(conn, batch_id, **config))
    return {"batch": batch, "preview": preview}


def recent_batches(ctx, *, limit: int = 20) -> dict:
    """`{"batches", "waiting"}` for the Import page, each newest first: the
    batches past staging, and those previewed but not committed."""
    with get_db(ctx.db_path) as conn:
        # One snapshot: a batch discarded or committed meanwhile is neither
        # missing half way through nor in the wrong list.
        conn.execute("BEGIN")
        return {
            "batches": intake.recent_batches(conn, limit=limit),
            "waiting": intake.waiting_batches(conn),
        }


def batch_rows(ctx, batch_id: int, *, limit: int = 50, offset: int = 0) -> dict:
    """Every stored row of a batch, flagged or not, newest first, in the shape
    of a sync's `booked` list: `{"total", "limit", "offset", "rows"}`.

    Raises `intake.BatchNotFound`.
    """
    limit, offset = intake.page_bounds(limit, offset)
    config = load_config(ctx, rules=False)
    with get_db(ctx.db_path) as conn:
        intake.batch_status(conn, batch_id)
        listing = intake.list_imported(
            conn, batch_id=batch_id, limit=limit, offset=offset, **_booking_config(config),
        )
    return {
        "total": listing["total"], "limit": limit, "offset": offset,
        "rows": [intake.booked_row(view) for view in listing["transactions"]],
    }


def _known_tags(db_path) -> set[str]:
    return {tag["name"] for tag in config_store.list_tags(db_path)}


# -----------------------------------------------------------------------------
# Staging, commit, undo, retry
# -----------------------------------------------------------------------------


def _staged_answer(conn, batch_id: int, config: dict) -> dict:
    preview = intake.preview(conn, batch_id, **config)
    batch = intake.batch_status(conn, batch_id)
    return {"batch_id": batch_id, "batch": batch, "preview": preview_view(preview)}


def stage(ctx, path: Path | str, *, source: str | None = None, filename: str | None = None) -> dict:
    """Stage a file and answer with its preview. Raises `intake.StagingError`."""
    config = load_config(ctx)
    with get_db(ctx.db_path) as conn:
        staged = intake.stage_file(conn, path, source=source, filename=filename)
        return _staged_answer(conn, staged.batch_id, config)


def apply_account_mappings(ctx, source: str, mappings: Any) -> list[dict]:
    """Create or update the import accounts a commit maps, before it runs.

    Each mapping is an import account without `source` (the batch's), and
    may carry `replaces`, the id of an import account it takes over from its
    `starts_on` (a Fidelity card replacing a Monarch account, say).
    Raises `ValueError` with `field` as `account_mappings[i].<field>`.
    """
    if mappings is None:
        return []
    if not isinstance(mappings, list):
        raise with_field(ValueError("account_mappings must be a list"), "account_mappings")
    known = ledger_keys(ctx)
    existing = {
        account["source_account"]: account
        for account in config_store.list_import_accounts(ctx.db_path, source=source)
    }
    written: list[dict] = []
    for index, mapping in enumerate(mappings):
        prefix = f"account_mappings[{index}]"
        if not isinstance(mapping, dict):
            raise with_field(ValueError(f"{prefix} must be an object"), prefix)
        unknown = sorted(str(key) for key in mapping if key not in MAPPING_FIELDS)
        if unknown:
            raise with_field(
                ValueError("unknown field(s): " + ", ".join(unknown)), f"{prefix}.{unknown[0]}",
            )
        if not isinstance(mapping.get("source_account"), str):
            raise with_field(
                ValueError("source_account is required"), f"{prefix}.source_account",
            )
        try:
            current = existing.get(mapping["source_account"])
            if current is None:
                account = config_store.create_import_account(
                    ctx.db_path, known_ledgers=known, source=source, **mapping,
                )
            else:
                changes = {k: v for k, v in mapping.items() if k != "source_account"}
                account = config_store.update_import_account(
                    ctx.db_path, current["id"], known_ledgers=known, **changes,
                )
        except ValueError as exc:
            inner = getattr(exc, "field", None)
            raise with_field(exc, f"{prefix}.{inner}" if inner else prefix) from None
        written.append(account)
    return written


def create_import_account(ctx, *, framework_config=None, user_id=None, **fields) -> dict:
    """Create an import account, then book the stored rows that waited on it.

    `{"import_account", "rebook"}`. Raises as `config_store.create_import_account`.
    `framework_config` and `user_id` queue the model pass for rows it now
    wants (`rebook_unmapped`).
    """
    account = config_store.create_import_account(
        ctx.db_path, known_ledgers=ledger_keys(ctx), **fields,
    )
    return {
        "import_account": account,
        "rebook": rebook_unmapped(
            ctx, account, framework_config=framework_config, user_id=user_id,
        ),
    }


def update_import_account(
    ctx, account_id: int, *, framework_config=None, user_id=None, **fields,
) -> dict:
    """Update an import account, then book the stored rows that waited on it.

    `{"import_account", "rebook"}`, both None for an unknown id. Raises as
    `config_store.update_import_account`. `framework_config` and `user_id`
    as for the create.
    """
    account = config_store.update_import_account(
        ctx.db_path, account_id, known_ledgers=ledger_keys(ctx), **fields,
    )
    if account is None:
        return {"import_account": None, "rebook": None}
    return {
        "import_account": account,
        "rebook": rebook_unmapped(
            ctx, account, framework_config=framework_config, user_id=user_id,
        ),
    }


def rebook_unmapped(ctx, account: dict, *, framework_config=None, user_id=None) -> dict:
    """Classify again and book the stored rows flagged `unmapped_account` on
    this import account (`intake.rebook_unmapped`), so the account's own tag
    rule and any `ledger_account` condition reach them on save.

    Under the import lock. When an import or a sync holds it, nothing is
    rebooked here (`{"status": "skipped", "reason": "busy"}`): the next sync's
    `apply_source_changes` books every row whose account has been mapped.
    A commit's own mappings (`apply_account_mappings`) do not come here: a
    file row is never stored unmapped, and the commit holds the lock. With
    `[money] classifier` on, rows the model never answered are queued for it.
    """
    key = (account["source"], account["source_account"])
    with get_db(ctx.db_path) as conn:
        waiting = conn.execute(
            "SELECT 1 FROM money_transactions WHERE source = ? AND source_account = ?"
            " AND EXISTS (SELECT 1 FROM json_each(review_flags_json)"
            " WHERE value = 'unmapped_account') LIMIT 1",
            key,
        ).fetchone()
    if waiting is None:
        return {"status": "ok", "booked": 0, "skipped": {}, "booking": None}
    config = load_config(ctx)
    try:
        with import_lock(ctx.db_path):
            with get_db(ctx.db_path) as conn:
                result = intake.rebook_unmapped(
                    conn, source_accounts=[key], rules=config["rules"],
                    model_pass=classifier_on(framework_config), **_booking_config(config),
                )
    except ImportBusy:
        logger.info("money_import_unmapped_rebook_skipped reason=busy")
        return {"status": "skipped", "reason": "busy"}
    queue_classifier(framework_config, user_id, result.pending_batches)
    return result.as_dict()


def update_tag(ctx, tag_id: int, **fields) -> dict:
    """Change a tag; a rename also carries it into every ledger entry.

    `{"tag", "booking", "entries"}`: `tag` None for an unknown id; `booking`
    the pass over the stored rows that carry the tag, None when there were
    none; `entries` None when the name stayed, else `{"rebooked",
    "in_place", "left"}`: entries the booking pass rewrote, entries whose tag
    was rewritten in their text (an `edited:` or `legacy` entry, one typed
    by hand), and each entry still carrying the old name
    (`tag_rename.rename_tag_in_ledgers`). A rename holds the import lock
    across the store rewrite, the booking pass and the text pass, so a
    commit or sync classifying under the old name cannot land between them;
    `ImportBusy` when one holds it. Raises as `config_store.update_tag`
    otherwise.
    """
    current = config_store.get_tag(ctx.db_path, tag_id)
    if current is None:
        return {"tag": None, "booking": None, "entries": None}
    if "name" not in fields or not _renames(current["name"], fields["name"]):
        return {
            "tag": config_store.update_tag(ctx.db_path, tag_id, **fields),
            "booking": None, "entries": None,
        }
    with import_lock(ctx.db_path):
        tag = config_store.update_tag(ctx.db_path, tag_id, **fields)
        if tag is None:
            return {"tag": None, "booking": None, "entries": None}
        booking = _rebook_tagged(ctx, tag["name"])
        rewritten = tag_rename.rename_tag_in_ledgers(ctx.ledgers, current["name"], tag["name"])
    entries = {"rebooked": booking.replaced if booking is not None else 0, **rewritten}
    return {
        "tag": tag,
        "booking": booking.as_dict() if booking is not None else None,
        "entries": entries,
    }


def _rebook_tagged(ctx, name: str) -> intake.BookingResult | None:
    """`sync_rows` over every stored row carrying the tag, on the row or on
    a split part; None when there are none."""
    config = load_config(ctx, rules=False)
    with get_db(ctx.db_path) as conn:
        stored = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'money_transactions'"
        ).fetchone()
        if stored is None:
            return None
        ids = []
        for row in conn.execute(
            "SELECT id, splits_json,"
            " EXISTS (SELECT 1 FROM json_each(t.tags_json) WHERE value = ?) OR"
            " EXISTS (SELECT 1 FROM json_each(t.rule_tags_json) WHERE value = ?) AS tagged"
            " FROM money_transactions t WHERE tagged OR t.splits_json != '[]'"
            " ORDER BY id",
            (name, name),
        ):
            parts = splits.parts_from_json(row["splits_json"], txn_id=row["id"])
            if row["tagged"] or any(name in part.tags for part in parts):
                ids.append(row["id"])
        if not ids:
            return None
        return intake.sync_rows(conn, ids, **_booking_config(config))


def _renames(stored: str, requested: Any) -> bool:
    """Whether a requested name is a valid one other than the stored one. An
    invalid one is not, so the store refuses it without waiting on the lock."""
    try:
        return validate_tag_name(requested) != stored
    except ValueError:
        return False


def household_mappings(ctx, pairs: list[str]) -> list[dict]:
    """`ACCOUNT=Assets:...` pairs (the CLI's and the skill's `--map`) as
    account mappings onto the ledger that takes everything."""
    if not pairs:
        return []
    household = intake.household_ledger(
        config_store.list_ledger_settings(ctx.db_path), ctx.ledgers,
    )
    if household is None:
        raise ValueError("no ledger takes everything, so --map has no ledger to map into")
    out = []
    for pair in pairs:
        source_account, sep, account = pair.rpartition("=")
        if not sep or not source_account or not account:
            raise ValueError("--map takes ACCOUNT=Assets:...")
        out.append({"source_account": source_account, "ledgers": {household: account}})
    return out


def commit(ctx, batch_id: int, *, framework_config, user_id: str, account_mappings=None) -> dict:
    """Map, commit and book a staged batch, then queue the classifier.

    Raises `ImportBusy`, `intake.BatchNotFound`, `intake.BatchStateError`,
    `intake.UnmappedAccountsError` and `ValueError` (a bad mapping).
    """
    with import_lock(ctx.db_path):
        with get_db(ctx.db_path) as conn:
            batch = intake.batch_status(conn, batch_id)
        if batch["state"] != "staged":
            raise intake.BatchStateError(
                f"import batch {batch_id} is {batch['state']}, not staged"
            )
        mapped = apply_account_mappings(ctx, batch["source"], account_mappings)
        config = load_config(ctx)
        model_pass = classifier_on(framework_config)
        with get_db(ctx.db_path) as conn:
            result = intake.commit_batch(conn, batch_id, model_pass=model_pass, **config)
            batch = intake.batch_status(conn, batch_id)
    queued = batch["model_state"] == "pending" and queue_classifier(
        framework_config, user_id, [batch_id],
    )
    return {
        "batch": batch,
        "result": {**asdict(result), "booking": result.booking.as_dict()},
        "mapped_accounts": [account["id"] for account in mapped],
        "classifier_queued": queued,
    }


def discard(ctx, batch_id: int) -> dict:
    """Discard a staged batch. It touches no ledger, so it takes no import lock.

    Unlike `undo`, it refuses (`intake.BatchStateError`) a batch that was
    committed meanwhile, so a page that still shows the preview cannot take
    booked transactions out.
    """
    with get_db(ctx.db_path) as conn:
        result = intake.discard_staged(conn, batch_id)
    return {"result": asdict(result)}


def undo(ctx, batch_id: int) -> dict:
    """Undo a committed batch, or discard a staged one.

    Raises `ImportBusy` for a committed batch while another commit, undo or
    retry runs; a staged one is discarded without the lock.
    """
    with get_db(ctx.db_path) as conn:
        staged = intake.batch_status(conn, batch_id)["state"] == "staged"
    if staged:
        return discard(ctx, batch_id)
    config = load_config(ctx, rules=False)
    with import_lock(ctx.db_path):
        with get_db(ctx.db_path) as conn:
            result = intake.undo_batch(conn, batch_id, ledgers=config["ledgers"])
    return {"result": asdict(result)}


def retry(ctx, batch_id: int) -> dict:
    """Run the batch's bookings again: the retry after a ledger refused them."""
    config = load_config(ctx, rules=False)
    with import_lock(ctx.db_path):
        with get_db(ctx.db_path) as conn:
            booking = intake.sync_batch(conn, batch_id, **_booking_config(config))
            batch = intake.batch_status(conn, batch_id)
    return {"batch": batch, "booking": booking.as_dict()}


# -----------------------------------------------------------------------------
# Statement conversion
#
# A dropped file a store source reads is staged as it is. Anything else
# becomes a conversion (`core/conversion/store.py`): converted here when code
# alone can read it (OFX, a delimited or XLSX file with a saved layout), else handed
# to the daemon's model with its bytes. `receive` and `stage_conversion` write
# no ledger, so neither takes the import lock.
# -----------------------------------------------------------------------------

STAGE_CONVERSION_FIELDS = ("account", "flip_signs", "remember_layout", "layout_label")
LAYOUT_FIELDS = ("label", "account")
_LAYOUT_VIEW_KEYS = ("id", "label", "account", "created_at", "last_used_at", "use_count")


class NeedsModel(ConversionError):
    """The file needs the model, and this call may not use it. `columns` are
    the standard CSV's, for a caller pointing at the format."""

    def __init__(self, message: str, columns: tuple[str, ...]):
        super().__init__(message, reason="needs_model")
        self.columns = columns


class TooManyConversions(RuntimeError):
    """The user already has `MAX_PENDING_CONVERSIONS` conversions waiting or running."""


class AccountRequired(ValueError):
    """A converted statement names no account and the caller gave none."""

    def __init__(self, account_hint: str):
        super().__init__(
            "This statement does not name its account: give the account it is for with --account"
        )
        self.account_hint = account_hint


def statement_conversion_on(framework_config) -> bool:
    if framework_config is None:
        return False
    settings = getattr(framework_config, "money", None)
    return bool(getattr(settings, "statement_conversion", False))


def _needs_model(*, conversion_off: bool) -> NeedsModel:
    from istota.money.core.importers import standard_csv

    required = ", ".join(standard_csv.REQUIRED)
    optional = ", ".join(c for c in standard_csv.COLUMNS if c not in standard_csv.REQUIRED)
    why = (
        "Statement conversion is turned off" if conversion_off
        else "Reading this file's columns needs the model, which this command does not call"
    )
    return NeedsModel(
        f"{why}. Without it Istota reads a standard CSV, an OFX or QFX file, a Fidelity Full "
        "View export, or a CSV or XLSX file whose layout was saved on the Import page. Write the "
        f"transactions as a standard CSV (columns {required}; optional {optional}; a negative "
        "amount is money leaving the account) and import that.",
        standard_csv.COLUMNS,
    )


def _other_source(source: str) -> str:
    """Why a file of a source the store does not read is refused."""
    from istota.money.core.importers import IMPORT_SOURCES

    if IMPORT_SOURCES[source].kind == "positions":
        return (
            f"{source} is a positions source: import it as a portfolio snapshot "
            "(the Portfolio page's Import, or `portfolio import`), not as transactions"
        )
    return (
        f"{source} is read by `import-csv`, which imports into a ledger directly, "
        "not through the transaction import"
    )


def receive(
    ctx,
    path: Path | str,
    *,
    filename: str,
    framework_config,
    user_id: str,
    source: str | None = None,
    allow_model: bool = True,
) -> dict:
    """The one entry for a dropped file.

    A file a store source reads (or `source` names) is staged and answered as
    `stage` answers. An OFX file, or a delimited file whose header has a saved
    layout, is converted here and answered as `{"conversion": view}`, `done`.
    Anything else needs the model: with `[money] statement_conversion` on and
    `allow_model`, a `pending` conversion holds the bytes, the daemon is asked
    to run it and the answer is that conversion.

    Raises `intake.StagingError` for a file of a source the store does not
    read, `ConversionError` for a file nothing reads, `NeedsModel` when the
    model is off or not allowed, and `TooManyConversions`.
    """
    from istota.money import convert_requests
    from istota.money.core.conversion import convert, store
    from istota.money.core.importers import detect_source

    if source is not None:
        return stage(ctx, path, source=source, filename=filename)
    path = Path(path)
    kind = convert.classify_file(path)
    if kind == convert.NATIVE:
        return stage(ctx, path, filename=filename)
    detected = detect_source(path)
    if detected is not None:
        raise intake.StagingError(_other_source(detected))
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ConversionError(f"Cannot read the file ({type(exc).__name__})") from exc
    with get_db(ctx.db_path) as conn:
        result = convert.convert_deterministic(conn, path, kind)
        if result is not None:
            conversion_id = store.create_conversion(
                conn, filename=filename, data=data, kind=kind, result=result,
            )
            logger.info(
                "money_convert_done user=%s conversion=%s method=%s rows=%d errors=%d",
                user_id, conversion_id, result.method, len(result.rows), len(result.errors),
            )
            return {"conversion": store.conversion_view(conn, conversion_id)}
    if not allow_model or not statement_conversion_on(framework_config):
        raise _needs_model(conversion_off=allow_model)
    with get_db(ctx.db_path) as conn:
        with intake._write_txn(conn):
            if store.active_count(conn) >= convert_requests.MAX_PENDING_CONVERSIONS:
                raise TooManyConversions(
                    f"{convert_requests.MAX_PENDING_CONVERSIONS} statements are already being "
                    "read; wait for one to finish or cancel one"
                )
            conversion_id = store.create_conversion(conn, filename=filename, data=data, kind=kind)
    try:
        convert_requests.queue_conversion(framework_config, user_id, conversion_id)
    except Exception:  # noqa: BLE001 - a conversion nobody runs must not sit pending
        logger.warning("money_convert_queue_failed conversion=%s", conversion_id, exc_info=True)
        with get_db(ctx.db_path) as conn:
            store.fail_conversion(
                conn, conversion_id, "Could not hand the file to the daemon; try again",
            )
    with get_db(ctx.db_path) as conn:
        return {"conversion": store.conversion_view(conn, conversion_id)}


def conversion(ctx, conversion_id: int) -> dict:
    """`{"conversion"}`. Raises `store.ConversionNotFound`."""
    from istota.money.core.conversion import store

    with get_db(ctx.db_path) as conn:
        return {"conversion": store.conversion_view(conn, conversion_id)}


def _bool_option(options: dict, name: str, default: bool) -> bool:
    value = options.get(name, default)
    if not isinstance(value, bool):
        raise with_field(ValueError(f"{name} must be true or false"), name)
    return value


def _stage_options(options: dict) -> dict:
    unknown = sorted(str(key) for key in options if key not in STAGE_CONVERSION_FIELDS)
    if unknown:
        raise with_field(ValueError("unknown field(s): " + ", ".join(unknown)), unknown[0])
    account = options.get("account")
    if account is None:
        account = ""
    if not isinstance(account, str):
        raise with_field(ValueError("account must be text"), "account")
    label = options.get("layout_label")
    if label is not None and not isinstance(label, str):
        raise with_field(ValueError("layout_label must be text"), "layout_label")
    return {
        "account": account,
        "flip_signs": _bool_option(options, "flip_signs", False),
        "remember_layout": _bool_option(options, "remember_layout", True),
        "layout_label": label,
    }


def stage_conversion(ctx, conversion_id: int, **options) -> dict:
    """Stage a `done` conversion and answer as `stage` does.

    Options are `STAGE_CONVERSION_FIELDS`. Raises `ValueError` with `field`
    for a bad option, `store.ConversionNotFound`, `store.ConversionStateError`,
    `ConversionError` (an account that is not one line) and
    `intake.StagingError`.
    """
    from istota.money.core.conversion import store

    validated = _stage_options(options)
    config = load_config(ctx)
    with get_db(ctx.db_path) as conn:
        staged = store.stage_conversion(conn, conversion_id, **validated)
        return _staged_answer(conn, staged.batch_id, config)


def cancel_conversion(ctx, conversion_id: int) -> dict:
    """Delete a conversion that is not staged. Raises as `store.delete_conversion`."""
    from istota.money.core.conversion import store

    with get_db(ctx.db_path) as conn:
        store.delete_conversion(conn, conversion_id)
    return {"removed": True}


def conversion_csv(
    ctx, conversion_id: int, *, account: str | None = None, flip_signs: bool = False,
) -> tuple[str, str]:
    """`(filename, text)`: a conversion's rows as a standard CSV download.

    `account` and `flip_signs` are applied as `stage_conversion` applies
    them, so the file is what Continue would stage; with no `account` the
    column stays empty when the file named none. Raises
    `store.ConversionNotFound`, `store.ConversionStateError` when there are
    no rows to give (not converted yet, failed, or committed), and
    `ConversionError` for an account that is not one line.
    """
    from istota.lib.filenames import safe_filename
    from istota.money.core.conversion import store

    if account is not None and not isinstance(account, str):
        raise with_field(ValueError("account must be text"), "account")
    if not isinstance(flip_signs, bool):
        raise with_field(ValueError("flip_signs must be true or false"), "flip_signs")
    with get_db(ctx.db_path) as conn:
        row = store.get_conversion(conn, conversion_id)
    if not row["csv_text"]:
        raise store.ConversionStateError(
            f"This conversion is {row['state']} and has no rows to download"
        )
    text = store.conversion_csv_text(row, account=account or "", flip_signs=flip_signs)
    stem = Path(row["filename"] or "statement").stem
    name = safe_filename(
        f"{stem}.standard.csv", ascii_only=True, fallback="statement.standard.csv",
    )
    return name, text


def import_file(
    ctx,
    path: Path | str,
    *,
    filename: str,
    account: str | None,
    framework_config,
    user_id: str,
    source: str | None = None,
) -> dict:
    """Stage a file for the CLI and the skill, which call no model.

    `receive` with `allow_model=False`; a conversion it answers (OFX, a saved
    layout) is staged at once with `account`, which a statement naming no
    account needs. Answers as `stage`, plus `conversion` (the view before
    staging) for a converted file. A conversion that cannot be staged is
    deleted. Raises as `receive` and `stage_conversion`, and `AccountRequired`.
    """
    answer = receive(
        ctx, path, filename=filename, framework_config=framework_config, user_id=user_id,
        source=source, allow_model=False,
    )
    view = answer.get("conversion")
    if view is None:
        return answer
    try:
        if not view["accounts_in_file"] and not (account or "").strip():
            raise AccountRequired(view["account_hint"])
        staged = stage_conversion(ctx, view["id"], account=account or "")
    except Exception:
        with contextlib.suppress(Exception):
            cancel_conversion(ctx, view["id"])
        raise
    return {**staged, "conversion": view}


def _layout_view(layout: dict) -> dict:
    return {key: layout[key] for key in _LAYOUT_VIEW_KEYS}


def layouts(ctx) -> dict:
    """`{"layouts"}`: saved file layouts, most recently used first."""
    from istota.money.core.conversion import store

    with get_db(ctx.db_path) as conn:
        return {"layouts": [_layout_view(layout) for layout in store.list_layouts(conn)]}


def update_layout(ctx, layout_id: int, **fields) -> dict:
    """Rename a saved layout or change the account it pre-fills. `{"layout"}`.

    Raises `ValueError` with `field`, `store.LayoutNotFound` and
    `ConversionError` (a label or account that is not one line).
    """
    from istota.money.core.conversion import store

    unknown = sorted(str(key) for key in fields if key not in LAYOUT_FIELDS)
    if unknown:
        raise with_field(ValueError("unknown field(s): " + ", ".join(unknown)), unknown[0])
    for name in LAYOUT_FIELDS:
        if name in fields and not isinstance(fields[name], str):
            raise with_field(ValueError(f"{name} must be text"), name)
    with get_db(ctx.db_path) as conn:
        return {"layout": _layout_view(store.update_layout(conn, layout_id, **fields))}


def delete_layout(ctx, layout_id: int) -> dict:
    """Delete a saved layout. Raises `store.LayoutNotFound`."""
    from istota.money.core.conversion import store

    with get_db(ctx.db_path) as conn:
        store.delete_layout(conn, layout_id)
    return {"removed": True}


# -----------------------------------------------------------------------------
# Review
# -----------------------------------------------------------------------------


def list_imported(ctx, **filters) -> dict:
    config = load_config(ctx, rules=False)
    with get_db(ctx.db_path) as conn:
        return intake.list_imported(conn, **filters, **_booking_config(config))


def get_imported(ctx, txn_id: int) -> dict:
    config = load_config(ctx, rules=False)
    with get_db(ctx.db_path) as conn:
        return intake.get_imported(conn, txn_id, **_booking_config(config))


def summary(ctx) -> dict:
    with get_db(ctx.db_path) as conn:
        return intake.imported_summary(conn)


def _answer_row(ctx, conn, txn_id: int, config: dict, booking) -> dict:
    return {
        "transaction": intake.get_imported(conn, txn_id, **_booking_config(config)),
        "booking": booking.as_dict(),
    }


def reclassify(ctx, txn_id: int, changes: Any) -> dict:
    config = load_config(ctx, rules=False)
    known = _known_tags(ctx.db_path)
    with get_db(ctx.db_path) as conn:
        booking = intake.reclassify(
            conn, txn_id, changes, known_tags=known, **_booking_config(config),
        )
        return _answer_row(ctx, conn, txn_id, config, booking)


def preview_reclassify(ctx, txn_id: int, changes: Any) -> dict:
    config = load_config(ctx, rules=False)
    known = _known_tags(ctx.db_path)
    with get_db(ctx.db_path) as conn:
        return intake.preview_reclassify(
            conn, txn_id, changes, known_tags=known, **_booking_config(config),
        )


def accept(ctx, txn_ids: list[int]) -> dict:
    config = load_config(ctx, rules=False)
    with get_db(ctx.db_path) as conn:
        booking = intake.accept(conn, txn_ids, **_booking_config(config))
        rows = intake.get_imported_rows(conn, txn_ids, **_booking_config(config))
    return {"transactions": rows, "booking": booking.as_dict()}


def _release(ctx, fn, txn_ids: list[int], ledger: Any) -> dict:
    config = load_config(ctx, rules=False)
    with get_db(ctx.db_path) as conn:
        booking = fn(conn, txn_ids, ledger, **_booking_config(config))
        rows = intake.get_imported_rows(conn, txn_ids, **_booking_config(config))
    return {"transactions": rows, "booking": booking.as_dict()}


def book_into(ctx, txn_ids: list[int], ledger: Any) -> dict:
    """Book rows into a ledger past `books_from` and its holds ("Book into").

    Like accept, no import lock: the release is one row write, then the sync.
    Raises `intake.ReleaseRefused`, `intake.TransactionNotFound` and
    `ValueError` with `field` `ledger`.
    """
    return _release(ctx, intake.book_into, txn_ids, ledger)


def leave_out(ctx, txn_ids: list[int], ledger: Any) -> dict:
    """Keep rows out of a ledger for good ("Leave out"); raises as `book_into`."""
    return _release(ctx, intake.leave_out, txn_ids, ledger)


def decide_duplicate(ctx, txn_id: int, decision: Any) -> dict:
    config = load_config(ctx, rules=False)
    with get_db(ctx.db_path) as conn:
        booking = intake.decide_duplicate(conn, txn_id, decision, **_booking_config(config))
        return _answer_row(ctx, conn, txn_id, config, booking)


RESET_TARGETS = ("ledger", "rules")


def reset(ctx, txn_id: int, to: Any) -> dict:
    """`to="ledger"` re-books diverged entries; `to="rules"` drops the user's classification."""
    if to not in RESET_TARGETS:
        raise with_field(ValueError("to must be ledger or rules"), "to")
    config = load_config(ctx, rules=(to == "rules"))
    with get_db(ctx.db_path) as conn:
        if to == "ledger":
            booking = intake.reset_bookings(conn, txn_id, **_booking_config(config))
        else:
            booking = intake.reset_to_rules(
                conn, txn_id, rules=config["rules"], **_booking_config(config),
            )
        return _answer_row(ctx, conn, txn_id, config, booking)


def preview_reset(ctx, txn_id: int) -> dict:
    """What `reset(to="ledger")` would write to each diverged booking. Writes nothing."""
    config = load_config(ctx, rules=False)
    with get_db(ctx.db_path) as conn:
        return intake.preview_reset(conn, txn_id, **_booking_config(config))


class ClassifierOff(RuntimeError):
    pass


def requeue_for_classifier(ctx, *, framework_config, user_id: str) -> dict:
    """Send the classifier the rows it failed on and the uncategorized ones.

    Raises `ClassifierOff` when `[money] classifier` is off.
    """
    from istota.money import classify_requests

    if not classifier_on(framework_config):
        raise ClassifierOff("the classifier is switched off")
    with get_db(ctx.db_path) as conn:
        count, batches = intake.requeue_for_classifier(conn)
    queued = 0
    for batch_id in batches:
        if classify_requests.queue_classification(framework_config, user_id, batch_id):
            queued += 1
    return {"requeued": count, "batches": batches, "queued": queued}


def apply_rule(
    ctx,
    rule_id: int,
    *,
    dry_run: bool,
    include_user: bool = False,
    limit: int = intake.APPLY_PAGE_LIMIT,
    offset: int = 0,
    token: str | None = None,
) -> dict | None:
    """Apply one rule's own actions to the stored rows it matches. None: no such rule.

    A dry run answers every change a page at a time and a `token`; applying
    needs that token back (`intake.ApplyPreviewStale` when the change set
    moved since) and takes the import lock, so no commit or sync writes rows
    meanwhile. A rule that exists but meets no stored row (switched off, or
    for a source the intake does not read) answers with nothing in scope.
    Each ledger the commit rewrites is backed up first by the ledger write.
    """
    limit, offset = intake.page_bounds(limit, offset)
    if not isinstance(include_user, bool):
        raise with_field(ValueError("include_user must be true or false"), "include_user")
    if not dry_run and not (isinstance(token, str) and token):
        raise with_field(
            ValueError("applying needs the token the dry run returned"), "token",
        )
    if config_store.get_transaction_rule(ctx.db_path, rule_id) is None:
        return None
    config = load_config(ctx)
    if not any(compiled.id == rule_id for compiled in config["rules"]):
        empty = intake.ApplyRuleResult(
            rule_id=rule_id, dry_run=dry_run, include_user=include_user,
            limit=limit, offset=offset, summary=intake.apply_summary([], left_user=0),
        )
        return {**asdict(empty), "booking": None}
    kwargs = {
        "dry_run": dry_run, "rules": config["rules"], "include_user": include_user,
        "limit": limit, "offset": offset, "token": token, **_booking_config(config),
    }
    if dry_run:
        with get_db(ctx.db_path) as conn:
            result = intake.apply_rule(conn, rule_id, **kwargs)
    else:
        with import_lock(ctx.db_path), get_db(ctx.db_path) as conn:
            result = intake.apply_rule(conn, rule_id, **kwargs)
    out = asdict(result)
    out["booking"] = result.booking.as_dict() if result.booking is not None else None
    return out


def resolve_category(db_path, value: str) -> int:
    """A category named by id or by its label (`Group › Name`), unarchived.

    Raises `ValueError` with `field` `category_id`.
    """
    categories = config_store.load_categories(db_path)
    text = str(value).strip()
    if text.isdigit():
        category_id = int(text)
        if category_id in categories:
            return category_id
        raise with_field(ValueError(f"no category with id {category_id}"), "category_id")
    wanted = text.casefold()
    hits = [
        c.id for c in categories.values()
        if not c.archived and wanted in (category_label(c).casefold(), c.name.casefold())
    ]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise with_field(ValueError("no category with that name"), "category_id")
    raise with_field(
        ValueError("more than one category has that name; give its id"), "category_id",
    )
