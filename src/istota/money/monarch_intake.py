"""Monarch into the transaction store, for a user switched to `intake_mode = 'store'`.

The legacy sync (`core/transactions.sync_monarch`) writes each profile's
ledger straight from Monarch. Once switched, a sync stores Monarch's rows in
`money_transactions` instead, through the same planner, classifier and booker
a file import uses (`core/intake.py`): `ingest_rows` stores the new ids,
`apply_source_changes` brings the stored ones up to date with Monarch, and
`sync_bookings` writes every ledger a row routes to. `run-scheduled` and
`sync-monarch` come here instead of `sync_all_profiles` (`money/cli.py`).

Nothing here logs a description, payee, amount or account string.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, timedelta

from istota.money import config_store, intake_ops
from istota.money.core import intake
from istota.money.db import get_db, init_db

logger = logging.getLogger(__name__)

SOURCE = intake.MONARCH_SOURCE


def _normalize(payloads: list[dict]) -> tuple[list, int, int]:
    """The payloads as store rows, with the pending and unparseable counts."""
    from istota.money.core.transactions import normalize_monarch_for_store

    rows = []
    pending = 0
    unparseable = 0
    for payload in payloads:
        if payload.get("pending"):
            pending += 1
            continue
        row = normalize_monarch_for_store(payload)
        if row is None:
            unparseable += 1
            continue
        rows.append(row)
    return rows, pending, unparseable


def _fetch(ctx) -> tuple[list[dict], int]:
    """Monarch's rows over the lookback window, and the lookback in days."""
    from istota.money.core import transactions

    monarch = config_store.load_monarch(ctx.db_path, secrets=getattr(ctx, "secrets", None))
    lookback = monarch.sync.lookback_days
    return asyncio.run(transactions.fetch_monarch_transactions(monarch, lookback)), lookback


def _ingest_counts(result: intake.CommitResult) -> dict:
    return {
        "batch_id": result.batch_id,
        "inserted": result.inserted,
        "already_imported": result.already_imported,
        "before_start": result.before_start,
        "after_end": result.after_end,
        "not_imported": result.not_imported,
        "possible_duplicates": result.possible_duplicates,
        "uncategorized": result.uncategorized,
        "unmapped": result.unmapped,
        "replaced": result.replaced,
        "by_method": dict(result.by_method),
    }


def _change_counts(result: intake.SourceChangesResult) -> dict:
    return {
        "changed": result.changed,
        "reclassified": result.reclassified,
        "source_changed": result.source_changed,
        "lost_races": result.lost_races,
        "missing": result.missing,
        "returned": result.returned,
        "remapped": result.remapped.get("booked", 0),
    }


def _per_ledger(ctx, booking: intake.BookingResult) -> list[dict]:
    """The matcher's input, one element per ledger: `{"status", "ledger",
    "imported"}`, the shape `cli._sync_results` reads. `ledger` is the
    configured spelling, which is what an invoice's detection ledger is."""
    names = {entry["name"].lower(): entry["name"] for entry in ctx.ledgers}
    imported: dict[str, list[dict]] = {key: [] for key in names}
    for entry in booking.appended_entries:
        key = str(entry["ledger"]).lower()
        record = {key_: value for key_, value in entry.items() if key_ != "source_id"}
        record["ledger"] = names.get(key, entry["ledger"])
        record["monarch_id"] = entry.get("source_id", "")
        imported.setdefault(key, []).append(record)
    failed = {str(ledger).lower(): errors for ledger, errors in booking.failed.items()}
    out = []
    for key, records in imported.items():
        name = names.get(key, key)
        if key in failed:
            out.append({
                "status": "error", "ledger": name,
                "error": "; ".join(failed[key]) or "the ledger refused its entries",
            })
        else:
            out.append({"status": "ok", "ledger": name, "imported": records})
    return out


def _queue_classifier(ctx, batch_ids: list[int]) -> bool:
    from istota.money import classify_requests

    framework = getattr(ctx, "framework_config", None)
    user_id = getattr(ctx, "active_user", None)
    if not batch_ids or not intake_ops.classifier_on(framework) or not user_id:
        return False
    queued = False
    for batch_id in batch_ids:
        try:
            if classify_requests.queue_classification(framework, user_id, batch_id) is not None:
                queued = True
        except Exception:  # noqa: BLE001 - the sync is complete without the pass
            logger.warning("money_monarch_store_classifier_queue_failed batch=%s", batch_id,
                           exc_info=True)
    return queued


def _dry_run(ctx, config: dict, rows: list, pending: int, unparseable: int, fetched: int) -> dict:
    with get_db(ctx.db_path) as conn:
        preview = intake.ingest_preview(
            conn, SOURCE, rows, ledgers=config["ledgers"], routes=config["routes"],
            accounts=config["accounts"], rules=config["rules"],
        )
    return {
        "status": "ok", "intake_mode": "store", "dry_run": True, "fetched": fetched,
        "pending_skipped_count": pending, "unparseable_count": unparseable,
        **preview, "profiles": [],
    }


def sync_to_store(ctx, *, dry_run: bool = False) -> dict:
    """Fetch Monarch's lookback window into the store, and book it.

    Under the import lock, taken without waiting: when a file commit or
    another sync holds it the answer is `{"status": "skipped", "reason":
    "busy"}`, and the next scheduled run fetches the window again. Config is
    loaded before any write. Pending rows and rows whose date will not parse
    are dropped. New ids are stored and booked (`intake.ingest_rows`), the
    stored ones follow Monarch's changes (`intake.apply_source_changes`),
    and the classifier is queued when rows went `pending`.

    The answer carries counts, the overlap notices, and under `profiles` one
    element per ledger with the entries appended to it as `imported`, the
    invoice matcher's input. A ledger that refused its entries is an element
    with `status: error`; its rows stay stored and the next sync books them.
    A failed fetch, or any other failure, is `status: error` and never
    raised. A dry run plans and writes nothing, takes no lock, and counts
    only what would be stored.

    `ctx` carries `db_path`, `ledgers` and `secrets`, and for the classifier
    `framework_config` and `active_user`.
    """
    if dry_run:
        return _sync(ctx, dry_run=True)
    try:
        with intake_ops.import_lock(ctx.db_path):
            return _sync(ctx, dry_run=False)
    except intake_ops.ImportBusy:
        logger.info("money_monarch_store_sync_skipped reason=busy")
        return {"status": "skipped", "reason": "busy"}


def _sync(ctx, *, dry_run: bool) -> dict:
    try:
        init_db(ctx.db_path)
        config = intake_ops.load_config(ctx)
    except Exception as exc:  # noqa: BLE001 - reported to run-scheduled, never raised
        logger.warning("money_monarch_store_config_failed error=%s", type(exc).__name__)
        return {"status": "error", "error": f"Could not load the money config: {exc}"}
    try:
        payloads, lookback = _fetch(ctx)
    except Exception as exc:  # noqa: BLE001 - as sync_monarch reports a failed fetch
        logger.warning("money_monarch_store_fetch_failed error=%s", type(exc).__name__)
        return {"status": "error", "error": f"Failed to fetch transactions: {exc}"}
    # After the fetch, so a run that crosses midnight checks a window no wider
    # than the one Monarch answered for.
    window_end = date.today()
    window_start = window_end - timedelta(days=lookback)
    rows, pending, unparseable = _normalize(payloads)
    if dry_run:
        return _dry_run(ctx, config, rows, pending, unparseable, len(payloads))

    model_pass = intake_ops.classifier_on(getattr(ctx, "framework_config", None))
    try:
        with get_db(ctx.db_path) as conn:
            ingested = intake.ingest_rows(
                conn, SOURCE, rows, kind="sync", model_pass=model_pass, **config,
            )
            changes = intake.apply_source_changes(
                conn, rows, window_start=window_start, window_end=window_end,
                model_pass=model_pass, **config,
            )
            batch_ids = set(changes.pending_batches)
            if ingested.batch_id is not None and intake.batch_status(
                conn, ingested.batch_id,
            )["model_state"] == "pending":
                batch_ids.add(ingested.batch_id)
    except Exception as exc:  # noqa: BLE001 - reported to run-scheduled, never raised
        logger.warning("money_monarch_store_sync_failed error=%s", type(exc).__name__,
                       exc_info=True)
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}

    booking = intake.BookingResult()
    intake.merge_booking(booking, ingested.booking)
    intake.merge_booking(booking, changes.booking)
    queued = _queue_classifier(ctx, sorted(batch_ids))
    logger.info(
        "money_monarch_store_synced fetched=%d pending_skipped=%d inserted=%d "
        "already=%d changed=%d missing=%d appended=%d failed_ledgers=%d",
        len(payloads), pending, ingested.inserted, ingested.already_imported,
        changes.changed, changes.missing, booking.appended, len(booking.failed),
    )
    return {
        "status": "ok",
        "intake_mode": "store",
        "dry_run": False,
        "fetched": len(payloads),
        "pending_skipped_count": pending,
        "unparseable_count": unparseable,
        "ingest": _ingest_counts(ingested),
        "changes": _change_counts(changes),
        "booking": booking.as_dict(),
        "overlaps": ingested.overlaps,
        "out_of_range": ingested.out_of_range,
        "classifier_queued": queued,
        "profiles": _per_ledger(ctx, booking),
    }
