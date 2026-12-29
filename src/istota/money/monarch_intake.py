"""Monarch into the transaction store, for a user switched to `intake_mode = 'store'`.

The legacy sync (`core/transactions.sync_monarch`) writes each profile's
ledger straight from Monarch. Once switched, a sync stores Monarch's rows in
`money_transactions` instead, through the same planner, classifier and booker
a file import uses (`core/intake.py`): `ingest_rows` stores the new ids,
`apply_source_changes` brings the stored ones up to date with Monarch, and
`sync_bookings` writes every ledger a row routes to. `run-scheduled` and
`sync-monarch` come here instead of `sync_all_profiles` (`money/cli.py`).

`switch_to_store` moves a user from the legacy sync to this one, once, and
`backfill` fetches their older history into the store month by month.

Nothing here logs a description, payee, amount or account string.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, timedelta

from istota.money import config_store, intake_ops
from istota.money.core import intake
from istota.money.core.categories import with_field
from istota.money.db import get_db, init_db

logger = logging.getLogger(__name__)

SOURCE = intake.MONARCH_SOURCE
# Rows in a sync's `booked` list; a first sync stores hundreds.
BOOKED_LIMIT = 50
BACKFILL_SINCE = "monarch_backfill_since"
BACKFILL_THROUGH = "monarch_backfill_through"


class MonarchFetchFailed(RuntimeError):
    """The live Monarch fetch the switch plans from did not answer (502)."""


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


def _account_pairs(payloads: list[dict]) -> list[tuple[str, str]]:
    """`(Monarch account id, display name)` for every account the payloads name."""
    pairs = set()
    for payload in payloads:
        account = payload.get("account") or {}
        account_id = account.get("id")
        if account_id:
            pairs.add((str(account_id), str(account.get("displayName") or "")))
    return sorted(pairs)


def _take_store_intake(ctx, payloads: list[dict]) -> str:
    """`config_store.record_store_intake` for a sync about to store `payloads`."""
    outcome = config_store.record_store_intake(ctx.db_path, _account_pairs(payloads))
    if outcome == "refused":
        logger.info("money_monarch_store_sync_skipped reason=intake_mode")
    return outcome


_REFUSED = {
    "status": "skipped", "reason": "intake_mode",
    "error": "A Monarch profile was added before the first store sync, so Monarch "
             "syncs through the profiles; nothing was stored.",
}


def _fetch(ctx) -> tuple[list[dict], int]:
    """Monarch's rows over the lookback window, and the lookback in days."""
    from istota.money.core import transactions

    monarch = config_store.load_monarch(ctx.db_path, secrets=getattr(ctx, "secrets", None))
    lookback = monarch.sync.lookback_days
    with config_store.monarch_session_watch(ctx.db_path):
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
        "absent": result.absent,
        "returned": result.returned,
        "released": result.released,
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


def _booked(ctx, config: dict, batch_id: int | None, booking: intake.BookingResult) -> dict:
    """The rows this sync stored or whose entries it wrote, at most
    `BOOKED_LIMIT` of them, with `booked_total`, `booked_omitted` and
    `booked_omitted_batches`, the batches holding the rows the cap left out,
    for `intake_ops.batch_rows`.

    Rows from earlier batches come first, so in the usual case what the cap
    leaves out is this sync's own batch. Never raises: the sync has already
    committed, so a failed read is reported under `booked_error` with the
    counts null.
    """
    try:
        with get_db(ctx.db_path) as conn:
            found = conn.execute(
                "SELECT id, batch_id FROM money_transactions"
                " WHERE batch_id = ? OR id IN (SELECT value FROM json_each(?))"
                " ORDER BY batch_id = ?, txn_date DESC, id DESC",
                (batch_id, json.dumps(booking.written_rows), batch_id),
            ).fetchall()
            views = intake.get_imported_rows(
                conn, [row[0] for row in found[:BOOKED_LIMIT]],
                **intake_ops._booking_config(config),
            )
    except Exception as exc:  # noqa: BLE001 - the sync's own answer still goes back
        logger.warning("money_monarch_store_booked_failed error=%s", type(exc).__name__,
                       exc_info=True)
        return {"booked": [], "booked_total": None, "booked_omitted": None,
                "booked_omitted_batches": None,
                "booked_error": f"{type(exc).__name__}: {exc}"}
    booked = [intake.booked_row(view) for view in views]
    return {
        "booked": booked,
        "booked_total": len(found),
        "booked_omitted": len(found) - len(booked),
        "booked_omitted_batches": sorted({row[1] for row in found[BOOKED_LIMIT:]}),
    }


def _queue_classifier(ctx, batch_ids: list[int]) -> bool:
    return intake_ops.queue_classifier(
        getattr(ctx, "framework_config", None), getattr(ctx, "active_user", None), batch_ids,
    )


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


def sync_to_store(ctx, *, dry_run: bool = False, wait_seconds: float = 0.0) -> dict:
    """Fetch Monarch's lookback window into the store, and book it.

    Under the import lock: when a file commit or another sync still holds it
    after ``wait_seconds`` the answer is `{"status": "skipped", "reason":
    "busy"}`, and the next scheduled run fetches the window again. Config is
    loaded before any write. Pending rows and rows whose date will not parse
    are dropped. New ids are stored and booked (`intake.ingest_rows`), the
    stored ones follow Monarch's changes (`intake.apply_source_changes`),
    and the classifier is queued when rows went `pending`.

    The answer carries counts, the overlap notices, `booked` (the rows this
    sync stored or wrote an entry for, capped, see `_booked`), and under
    `profiles` one element per ledger with the entries appended to it as
    `imported`, the invoice matcher's input, which `cli._run_monarch_sync`
    drops from the printed answer. A ledger that refused its entries is an element
    with `status: error`; its rows stay stored and the next sync books them.
    A failed fetch, or any other failure, is `status: error` and never
    raised. A dry run plans and writes nothing, takes no lock, and counts
    only what would be stored.

    While a switch's booking pass is unfinished (`SWITCH_RESYNC_PENDING`),
    the sync first books every stored row again under the routes, as the
    switch would have, and answers how that went under `switch_resync`; the
    marker goes once no ledger refused.

    `ctx` carries `db_path`, `ledgers` and `secrets`, and for the classifier
    `framework_config` and `active_user`.
    """
    if dry_run:
        return _sync(ctx, dry_run=True)
    try:
        with intake_ops.import_lock(ctx.db_path, wait_seconds=wait_seconds):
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
    switch_resync = None
    if not dry_run and config_store.get_meta(ctx.db_path, config_store.SWITCH_RESYNC_PENDING):
        switch_resync = _finish_switch(ctx)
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

    # Before anything is stored: the first sync settles the account rules, so
    # its own rows are classified by them, and a profile added during the
    # fetch stops it rather than leaving the store and the legacy sync both on.
    outcome = _take_store_intake(ctx, payloads)
    if outcome == "refused":
        return dict(_REFUSED)
    if outcome == "written":
        try:
            config = intake_ops.load_config(ctx)
        except Exception as exc:  # noqa: BLE001 - as the load above
            logger.warning("money_monarch_store_config_failed error=%s", type(exc).__name__)
            return {"status": "error", "error": f"Could not load the money config: {exc}"}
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
    if switch_resync is not None and switch_resync["booking"] is not None:
        intake.merge_booking(booking, switch_resync["booking"])
    intake.merge_booking(booking, ingested.booking)
    intake.merge_booking(booking, changes.booking)
    queued = _queue_classifier(ctx, sorted(batch_ids))
    logger.info(
        "money_monarch_store_synced fetched=%d pending_skipped=%d inserted=%d "
        "already=%d changed=%d missing=%d appended=%d failed_ledgers=%d",
        len(payloads), pending, ingested.inserted, ingested.already_imported,
        changes.changed, changes.missing, booking.appended, len(booking.failed),
    )
    out = {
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
        **_booked(ctx, config, ingested.batch_id, booking),
        "profiles": _per_ledger(ctx, booking),
    }
    if switch_resync is not None:
        out["switch_resync"] = _resync_view(switch_resync)
    return out


def _resync_stored(ctx) -> intake.BookingResult:
    """Every stored row booked again under the routes as they are now."""
    config = intake_ops.load_config(ctx, rules=False)
    with get_db(ctx.db_path) as conn:
        ids = [r[0] for r in conn.execute("SELECT id FROM money_transactions ORDER BY id")]
        return intake.sync_rows(conn, ids, **config)


def _finish_switch(ctx) -> dict:
    """The switch's booking pass over every stored row, run by the switch and,
    until it completes, by each store sync. The marker goes only once it ran
    with no ledger refusing. Never raises: `{"booking", "error"}`."""
    try:
        booking = _resync_stored(ctx)
    except Exception as exc:  # noqa: BLE001 - the marker stays; the next sync retries
        logger.warning("money_monarch_switch_resync_failed error=%s", type(exc).__name__,
                       exc_info=True)
        return {"booking": None, "error": f"{type(exc).__name__}: {exc}"}
    if booking.failed:
        logger.warning("money_monarch_switch_resync_refused ledgers=%d", len(booking.failed))
    else:
        config_store.delete_meta(ctx.db_path, config_store.SWITCH_RESYNC_PENDING)
    return {"booking": booking, "error": None}


def _resync_view(outcome: dict) -> dict:
    booking = outcome["booking"]
    complete = booking is not None and not booking.failed
    view = {
        "status": "ok" if complete else "partial",
        "booking": booking.as_dict() if booking is not None else None,
    }
    if outcome["error"]:
        view["error"] = outcome["error"]
    return view


# -----------------------------------------------------------------------------
# Import accounts for the Monarch accounts
# -----------------------------------------------------------------------------


_CARD_WORDS = ("card", "credit", "visa", "mastercard", "amex", "discover")


def _household_suggestion(label: str, known_accounts=()) -> str:
    """An account for a Monarch account in the household ledger, to be edited.

    The root follows what an account map already books this account to,
    when that is an asset or a liability; otherwise a card word in the name
    makes it a liability, and anything else an asset.
    """
    from istota.money.core.transactions import account_component

    roots = {account.split(":", 1)[0] for account in known_accounts}
    if roots & {"Assets", "Liabilities"} == {"Liabilities"}:
        root = "Liabilities"
    elif roots & {"Assets", "Liabilities"} == {"Assets"}:
        root = "Assets"
    else:
        lowered = label.lower()
        root = "Liabilities" if any(word in lowered for word in _CARD_WORDS) else "Assets"
    return f"{root}:{account_component(label or 'Monarch')}"


def _map_lookup(mapping: dict[str, str], label: str) -> str | None:
    if label in mapping:
        return mapping[label]
    folded = label.casefold()
    for name, account in mapping.items():
        if name.casefold() == folded:
            return account
    return None


def _proposal(
    source_account: str | None, label: str, seen: bool, existing: dict | None,
    household: str | None, profile_maps: list[tuple[str, dict[str, str]]],
) -> dict:
    ledgers = dict(existing["ledgers"]) if existing else {}
    suggested = []
    mapped = [
        (ledger, account) for ledger, mapping in profile_maps
        if (account := _map_lookup(mapping, label))
    ]
    if household and household not in ledgers:
        ledgers[household] = _household_suggestion(
            label, [account for _, account in mapped],
        )
        suggested.append(household)
    for ledger, account in mapped:
        if ledger not in ledgers:
            ledgers[ledger] = account
            suggested.append(ledger)
    ready = existing is not None and (
        not existing["enabled"] or household is None
        or bool(existing["ledgers"].get(household))
    )
    return {
        "source_account": source_account,
        "label": label,
        "seen": seen,
        "import_account_id": existing["id"] if existing else None,
        "enabled": existing["enabled"] if existing else None,
        "ledgers": ledgers,
        "suggested": suggested,
        "ready": ready,
    }


def _default_household(ctx, settings: list[dict], profile_ledgers=()) -> str | None:
    """The ledger an `all` route names (not a profile's), else one named household,
    else the ledger the routes send everything to (`intake.household_ledger`)."""
    names = [entry["name"].lower() for entry in ctx.ledgers]
    for route in settings:
        ledger = route["ledger"]
        if route["takes"] == "all" and ledger in names and ledger not in profile_ledgers:
            return ledger
    if "household" in names:
        return "household"
    ordered = config_store.order_ledgers(ctx.db_path, list(ctx.ledgers))
    fallback = intake.household_ledger(settings, ordered)
    return fallback if fallback is not None and fallback not in profile_ledgers else None


def propose_import_accounts(
    ctx, *, payloads: list[dict] | None = None, household: str | None = None,
    monarch=None,
) -> list[dict]:
    """One entry per Monarch account, with what its import account would book.

    The accounts are those in Monarch's rows over the lookback window
    (`payloads`, fetched when not given) and every name a profile's account
    map holds. Each entry: `source_account` (Monarch's account id, None for
    a map name no row showed), `label`, `seen`, `import_account_id` and
    `enabled` of the import account it has, `ledgers` (its accounts, plus a
    suggestion for the household ledger from the display name and for each
    profile's ledger from its account map, listed in `suggested`), and
    `ready` (it has an import account with a household account, or one that
    is disabled).
    """
    if monarch is None:
        monarch = config_store.load_monarch(ctx.db_path, secrets=getattr(ctx, "secrets", None))
    if payloads is None:
        payloads, _lookback = _fetch(ctx)
    if household is None:
        household = _default_household(ctx, config_store.list_ledger_settings(ctx.db_path))
    imports = config_store.list_import_accounts(ctx.db_path, source=SOURCE)
    by_id = {account["source_account"]: account for account in imports}
    by_label = {account["label"].casefold(): account for account in imports if account["label"]}
    profile_maps = [(profile.ledger.lower(), profile.accounts) for profile in monarch.profiles]

    seen: dict[str, str] = {}
    for payload in payloads:
        account = payload.get("account") or {}
        account_id = str(account.get("id") or "")
        if account_id and account_id not in seen:
            seen[account_id] = str(account.get("displayName") or "")
    out = [
        _proposal(account_id, label, True, by_id.get(account_id), household, profile_maps)
        for account_id, label in seen.items()
    ]
    labels = {label.casefold() for label in seen.values()}
    for _ledger, mapping in profile_maps:
        for name in mapping:
            if name.casefold() in labels:
                continue
            labels.add(name.casefold())
            existing = by_label.get(name.casefold())
            out.append(_proposal(
                existing["source_account"] if existing else None, name, False, existing,
                household, profile_maps,
            ))
    return out


# -----------------------------------------------------------------------------
# The switch
# -----------------------------------------------------------------------------


def _cutover(value, today: date) -> str:
    if value in (None, ""):
        return today.isoformat()
    cutover = config_store._account_date(value, "cutover")
    if cutover > today.isoformat():
        raise with_field(ValueError(
            "cutover must be on or before today: neither the old sync nor the store "
            "would book the days in between",
        ), "cutover")
    return cutover


def _household_problem(ctx, settings, household, adopts) -> tuple[str | None, dict | None]:
    names = [entry["name"].lower() for entry in ctx.ledgers]
    archived = config_store.archived_ledgers(ctx.db_path)
    if household:
        key = str(household).strip().lower()
    else:
        key = _default_household(ctx, settings, adopts)
    if key is None:
        return None, {
            "precondition": "household",
            "message": "no ledger takes every transaction; name the one that should",
        }
    if key not in names:
        return None, {"precondition": "household", "message": f"there is no ledger named {key}"}
    if key in archived:
        return None, {
            "precondition": "household", "message": f"the {key} ledger is archived",
        }
    return key, None


def _profile_ledgers(ctx, monarch) -> tuple[dict[str, str], list[dict]]:
    names = [entry["name"].lower() for entry in ctx.ledgers]
    archived = config_store.archived_ledgers(ctx.db_path)
    adopts: dict[str, str] = {}
    problems = []
    for profile in monarch.profiles:
        ledger = profile.ledger.lower()
        if ledger not in names or ledger in archived:
            problems.append({
                "precondition": "profiles",
                "message": f"the Monarch profile {profile.name} books into {ledger}, "
                           "which is not a ledger in use",
            })
        elif ledger in adopts:
            problems.append({
                "precondition": "profiles",
                "message": f"the Monarch profiles {adopts[ledger]} and {profile.name} both "
                           f"book into {ledger}; a ledger adopts one profile",
            })
        else:
            adopts[ledger] = profile.name
    return adopts, problems


def _include_rules(monarch, routes: list[dict]) -> tuple[list[dict], list[dict]]:
    """One rule per Monarch include tag, adding the route tag of each profile
    ledger that includes it (`{tag, adds}`), and a notice per profile with no
    include tag. A profile ledger that takes everything needs no tag, so a
    Monarch tag only such profiles include gets no rule.
    """
    route_tags = {
        route["ledger"]: route["tag"] for route in routes if route["takes"] == "tagged"
    }
    rules: dict[str, dict] = {}
    notices = []
    for profile in monarch.profiles:
        ledger = profile.ledger.lower()
        route_tag = route_tags.get(ledger)
        if not profile.tags.include and route_tag:
            notices.append({
                "kind": "no_include_tag", "profile": profile.name,
                "message": f"the Monarch profile {profile.name} has no include tag: after the "
                           f"switch {ledger} takes only rows tagged #{route_tag}",
            })
        for tag in profile.tags.include:
            rule = rules.setdefault(tag.casefold(), {"tag": tag, "adds": []})
            if route_tag and route_tag not in rule["adds"]:
                rule["adds"].append(route_tag)
    return [rule for rule in rules.values() if rule["adds"]], notices


def _route_problems(routes: list[dict], adopts: dict[str, str], archived) -> list[dict]:
    return [{
        "precondition": "profiles",
        "message": f"the ledgers {' and '.join(ledgers)} would all take rows tagged #{tag}; "
                   "give each profile's ledger a route on a tag of its own first",
        "ledgers": ledgers,
    } for tag, ledgers in config_store.switch_tag_collisions(routes, adopts, archived)]


_CHANGE_LABELS = {
    "takes": "takes", "tag": "tag", "default_contra": "default contra",
    "hold_model_routing": "holding model-routed rows",
}


def _change_value(field: str, value) -> str:
    if field == "tag":
        return f"#{value}" if value else "no tag"
    if field == "hold_model_routing":
        return "on" if value else "off"
    return str(value) if value else "none"


def _route_notices(routes: list[dict]) -> list[dict]:
    return [{
        "kind": "route_changed", "ledger": route["ledger"], "changes": route["changes"],
        "message": f"the switch changes the {route['ledger']} route: " + "; ".join(
            f"{_CHANGE_LABELS[c['field']]} {_change_value(c['field'], c['before'])} "
            f"becomes {_change_value(c['field'], c['after'])}"
            for c in route["changes"]
        ),
    } for route in routes if route["changes"]]


def _planned_settings(settings: list[dict], routes: list[dict], monarch) -> list[dict]:
    """`list_ledger_settings` as it would read after the switch."""
    lookbacks = {profile.name: profile.sync.lookback_days for profile in monarch.profiles}
    by_ledger = {row["ledger"]: dict(row) for row in settings}
    for route in routes:
        row = by_ledger.setdefault(route["ledger"], {"archived_at": None})
        row.update(route)
        row["lookback_days"] = lookbacks.get(route["adopts_profile"], monarch.sync.lookback_days)
    return list(by_ledger.values())


def switch_to_store(
    ctx, *, cutover=None, dry_run: bool = False, household=None, today: date | None = None,
) -> dict:
    """Move this user's Monarch sync from the legacy profiles to the store.

    Plans from a live fetch over the lookback window, then checks: the
    category conversion is applied (or there is nothing to convert), a
    ledger takes everything (`household`, else an `all` route's ledger, else
    one named household), each profile books into its own ledger in use,
    every Monarch account in the window has an import account with a
    household account (`propose_import_accounts`), and the enabled rules
    naming no ledger can be scoped to the one profile's ledger.

    A dry run answers the plan and every failed check (`ready`, `problems`),
    the counts the first store sync would make, and what booking every
    stored row again would do (`resync`); it writes nothing. The apply
    raises `config_store.SwitchRefused` on any failed check, takes the import
    lock, writes the routes, cutovers, include-tag rules, re-scoped rules and
    `intake_mode` in one transaction (`config_store.apply_monarch_switch`),
    then books every stored row again under the new routes with `sync_rows`:
    an entry a route no longer takes comes out, and one a ledger still takes
    but would not book now (before its cutover, near a legacy entry) stays
    and is flagged for Review. That pass runs after the config commits: when
    it raises or a ledger refuses its entries the answer is `status:
    partial` (with `error`, or the refusals in `resync.failed`), the switch
    stands, and each store sync runs the pass again until it completes
    (`config_store.SWITCH_RESYNC_PENDING`). The cutover is on or before today and
    defaults to today; `today` is the user's date (`_loader.user_today`), the
    server's when not given. Raises `MonarchFetchFailed` when the fetch fails and
    `ValueError` with `field` for a bad cutover.
    """
    today = today or date.today()
    cutover = _cutover(cutover, today)
    init_db(ctx.db_path)
    if config_store.monarch_intake_mode(ctx.db_path) == "store":
        raise config_store.SwitchRefused([{
            "precondition": "intake_mode",
            "message": "Monarch already feeds the transaction store",
        }])
    monarch = config_store.load_monarch(ctx.db_path, secrets=getattr(ctx, "secrets", None))
    settings = config_store.list_ledger_settings(ctx.db_path)
    names = [entry["name"].lower()
             for entry in config_store.order_ledgers(ctx.db_path, list(ctx.ledgers))]
    problems: list[dict] = []

    conversion = config_store.monarch_conversion_state(ctx.db_path)
    if not conversion["applied"] and conversion["convertible"]:
        problems.append({
            "precondition": "conversion",
            "message": f"convert the Monarch category rules first "
                       f"({conversion['convertible']} to convert)",
        })
    adopts, profile_problems = _profile_ledgers(ctx, monarch)
    household, household_problem = _household_problem(ctx, settings, household, adopts)
    if household_problem is not None:
        problems.append(household_problem)
    problems.extend(profile_problems)

    try:
        payloads, _lookback = _fetch(ctx)
    except Exception as exc:  # noqa: BLE001 - every fetch failure is the same answer
        logger.warning("money_monarch_switch_fetch_failed error=%s", type(exc).__name__)
        raise MonarchFetchFailed(f"Failed to fetch transactions: {exc}") from exc
    accounts = propose_import_accounts(
        ctx, payloads=payloads, household=household, monarch=monarch,
    )
    missing = [entry["label"] or entry["source_account"]
               for entry in accounts if entry["seen"] and not entry["ready"]]
    if household is not None and missing:
        problems.append({
            "precondition": "accounts",
            "message": "map each Monarch account to an import account with a "
                       f"{household} account: " + ", ".join(missing),
            "accounts": missing,
        })
    notices = [{
        "kind": "account_not_seen", "label": entry["label"],
        "message": f"{entry['label']} is in an account map but in no Monarch row of the "
                   "lookback window; a row on it later waits for an import account",
    } for entry in accounts if not entry["seen"] and entry["import_account_id"] is None]

    ledgerless = config_store.ledgerless_rules(ctx.db_path)
    rescope_ledger = next(iter(adopts)) if len(monarch.profiles) == 1 and adopts else None
    if ledgerless and rescope_ledger is None:
        problems.append({
            "precondition": "ledgerless_rules",
            "message": f"{len(ledgerless)} enabled rule(s) name no ledger; with "
                       f"{len(monarch.profiles)} Monarch profiles, scope each to a ledger "
                       "first (ids " + ", ".join(str(r["id"]) for r in ledgerless) + ")",
            "rule_ids": [rule["id"] for rule in ledgerless],
        })
    routes: list[dict] = []
    if household is not None:
        routes = config_store.monarch_switch_routes(
            config_store.list_ledger_routes(ctx.db_path), household=household, adopts=adopts,
            default_contras={p.ledger.lower(): p.sync.default_account for p in monarch.profiles},
            cutover=cutover,
        )
        problems.extend(_route_problems(
            routes, adopts, config_store.archived_ledgers(ctx.db_path),
        ))
        notices.extend(_route_notices(routes))
    include_rules, include_notices = _include_rules(monarch, routes)
    notices.extend(include_notices)

    if dry_run:
        return _switch_preview(
            ctx, monarch=monarch, settings=settings, routes=routes, payloads=payloads,
            cutover=cutover, household=household, problems=problems, notices=notices,
            accounts=accounts, include_rules=include_rules, ledgerless=ledgerless,
            rescope_ledger=rescope_ledger,
        )
    if problems:
        raise config_store.SwitchRefused(problems)

    with intake_ops.import_lock(ctx.db_path):
        written = config_store.apply_monarch_switch(
            ctx.db_path, routes=routes, adopts=adopts, known_ledgers=names,
            include_rules=include_rules,
            rescope=[{"id": r["id"], "updated_at": r["updated_at"]} for r in ledgerless],
            rescope_ledger=rescope_ledger,
        )
        outcome = _finish_switch(ctx)
    view = _resync_view(outcome)
    booking = outcome["booking"]
    if booking is not None:
        logger.info(
            "money_monarch_switch_applied appended=%d removed=%d flagged=%d held=%d "
            "excluded=%d failed_ledgers=%d",
            booking.appended, booking.removed, booking.flagged, booking.held,
            booking.excluded, len(booking.failed),
        )
    result = {
        "status": view["status"], "dry_run": False, "intake_mode": "store",
        "cutover": cutover, "household": household, "routes": written["routes"],
        "include_rules": written["include_rules"], "rescoped": written["rescoped"],
        "retired": written["retired"], "resolved": written["resolved"],
        "notices": notices, "resync": view["booking"],
    }
    if "error" in view:
        result["error"] = view["error"]
    return result


def _switch_preview(
    ctx, *, monarch, settings, routes, payloads, cutover, household, problems, notices,
    accounts, include_rules, ledgerless, rescope_ledger,
) -> dict:
    config = intake_ops.load_config(ctx)
    planned = _planned_settings(settings, routes, monarch) if routes else config["routes"]
    rows, pending, unparseable = _normalize(payloads)
    with get_db(ctx.db_path) as conn:
        first_sync = intake.ingest_preview(
            conn, SOURCE, rows, ledgers=config["ledgers"], routes=planned,
            accounts=config["accounts"], rules=config["rules"],
        )
        resync = intake.preview_resync(
            conn, ledgers=config["ledgers"], routes=planned, accounts=config["accounts"],
            categories=config["categories"],
        )
    return {
        "status": "ok", "dry_run": True, "ready": not problems, "problems": problems,
        "notices": notices, "cutover": cutover, "household": household,
        "intake_mode": "store", "routes": routes, "accounts": accounts,
        "include_rules": include_rules,
        "rescope": [
            {"id": rule["id"], "name": rule["name"], "ledger": rescope_ledger}
            for rule in ledgerless
        ] if rescope_ledger else [],
        # Rules naming a Monarch account by display name, which no store row carries.
        **config_store.store_account_rule_changes(ctx.db_path),
        "first_sync": {
            "fetched": len(payloads), "pending_skipped_count": pending,
            "unparseable_count": unparseable, **first_sync,
        },
        "resync": resync,
    }


# -----------------------------------------------------------------------------
# The backfill
# -----------------------------------------------------------------------------


def _months(start: date, end: date) -> list[tuple[date, date]]:
    """`[start, end]` cut at month ends, oldest first."""
    out = []
    current = start
    while current <= end:
        if current.month == 12:
            next_month = date(current.year + 1, 1, 1)
        else:
            next_month = date(current.year, current.month + 1, 1)
        out.append((current, min(end, next_month - timedelta(days=1))))
        current = next_month
    return out


def _fetch_window(ctx, start: date, end: date) -> list[dict]:
    from istota.money.core.importers import monarch_api

    monarch = config_store.load_monarch(ctx.db_path, secrets=getattr(ctx, "secrets", None))
    client = monarch_api._build_client(monarch)
    return asyncio.run(monarch_api._fetch_all_pages(client, start, end))


def _pre_backfill_copies(ctx, today: date) -> list[str]:
    """A copy of every ledger a route books into, kept beside the rotating
    backups under a name they never prune, and never overwritten."""
    from istota.money.core.transactions import save_ledger_copy

    routes = intake.effective_routes(config_store.list_ledger_settings(ctx.db_path), ctx.ledgers)
    routed = {str(route["ledger"]).lower() for route in routes}
    copies = []
    for entry in ctx.ledgers:
        if entry["name"].lower() not in routed:
            continue
        path = entry["path"]
        name = f"{path.stem}.pre-backfill-{today.isoformat()}.beancount"
        copy = save_ledger_copy(path, name, keep_existing=True)
        if copy is not None:
            copies.append(str(copy))
    return copies


def backfill(ctx, *, since, until=None, today: date | None = None) -> dict:
    """Fetch Monarch's history from `since` into the store, a month at a time.

    Refuses (`ValueError`) unless the user is switched to the store. A run
    that starts afresh first copies each routed ledger to
    `backups/<stem>.pre-backfill-<date>.beancount`. Each month, oldest
    first, is fetched, then stored and booked as one `backfill` batch under
    the import lock, taken per month so a scheduled sync can run between
    months; `monarch_backfill_through` advances once the month is stored,
    whatever its bookings did, so a rerun resumes at the next month (a rerun
    from an earlier `since` starts again, deduplicating by Monarch id). A
    failed fetch, a held lock or any other failure stops the run after the
    last stored month and answers `status: stopped` with the reason.
    `until` defaults to `today`, the user's date (`_loader.user_today`), the
    server's when not given.
    """
    if config_store.monarch_intake_mode(ctx.db_path) != "store":
        raise ValueError(
            "the backfill fills the transaction store: run the switch first "
            "(istota money monarch switch-to-store)",
        )
    today = today or date.today()
    start_text = config_store._account_date(since, "since")
    if start_text is None:
        raise with_field(ValueError("since is required"), "since")
    end_text = config_store._account_date(until, "until") or today.isoformat()
    if end_text < start_text:
        raise with_field(ValueError("until is before since"), "until")
    start, end = date.fromisoformat(start_text), date.fromisoformat(end_text)

    stored_since = config_store.get_meta(ctx.db_path, BACKFILL_SINCE)
    stored_through = config_store.get_meta(ctx.db_path, BACKFILL_THROUGH)
    resuming = bool(stored_since and stored_through) and (
        stored_since <= start_text
        and start_text <= (date.fromisoformat(stored_through) + timedelta(days=1)).isoformat()
    )
    covered_since = stored_since if resuming else start_text
    through = stored_through if resuming else None
    first = start
    if resuming:
        first = max(start, date.fromisoformat(stored_through) + timedelta(days=1))
    result = {
        "status": "ok", "since": start_text, "until": end_text, "through": through,
        "months": [], "copies": [],
    }
    if first > end:
        return result
    if not resuming:
        result["copies"] = _pre_backfill_copies(ctx, today)

    model_pass = intake_ops.classifier_on(getattr(ctx, "framework_config", None))
    for month_start, month_end in _months(first, end):
        label = month_start.strftime("%Y-%m")
        try:
            payloads = _fetch_window(ctx, month_start, month_end)
        except Exception as exc:  # noqa: BLE001 - a CAPTCHA or rate limit stops the run
            logger.warning("money_monarch_backfill_fetch_failed month=%s error=%s",
                           label, type(exc).__name__)
            return {**result, "status": "stopped", "reason": "fetch_failed",
                    "error": f"stopped at {label}: {type(exc).__name__}: {exc}"}
        rows, pending, _unparseable = _normalize(payloads)
        if _take_store_intake(ctx, payloads) == "refused":
            return {**result, **_REFUSED, "status": "stopped"}
        try:
            with intake_ops.import_lock(ctx.db_path):
                config = intake_ops.load_config(ctx)
                with get_db(ctx.db_path) as conn:
                    ingested = intake.ingest_rows(
                        conn, SOURCE, rows, kind="backfill", model_pass=model_pass, **config,
                    )
                    queue = ingested.batch_id is not None and intake.batch_status(
                        conn, ingested.batch_id,
                    )["model_state"] == "pending"
                config_store.set_meta(ctx.db_path, BACKFILL_SINCE, covered_since)
                config_store.set_meta(ctx.db_path, BACKFILL_THROUGH, month_end.isoformat())
        except intake_ops.ImportBusy:
            logger.info("money_monarch_backfill_stopped reason=busy month=%s", label)
            return {**result, "status": "stopped", "reason": "busy",
                    "error": f"stopped at {label}: another import is running; run it again"}
        except Exception as exc:  # noqa: BLE001 - stopped after the last stored month
            logger.warning("money_monarch_backfill_failed month=%s error=%s",
                           label, type(exc).__name__, exc_info=True)
            return {**result, "status": "stopped", "reason": "error",
                    "error": f"stopped at {label}: {type(exc).__name__}: {exc}"}
        if queue:
            _queue_classifier(ctx, [ingested.batch_id])
        result["through"] = month_end.isoformat()
        result["months"].append({
            "start": month_start.isoformat(), "end": month_end.isoformat(),
            "fetched": len(payloads), "pending_skipped_count": pending,
            "batch_id": ingested.batch_id, "inserted": ingested.inserted,
            "already_imported": ingested.already_imported, "unmapped": ingested.unmapped,
            "possible_duplicates": ingested.possible_duplicates,
            "failed_ledgers": sorted(ingested.booking.failed),
        })
        logger.info(
            "money_monarch_backfill_month month=%s fetched=%d inserted=%d already=%d",
            label, len(payloads), ingested.inserted, ingested.already_imported,
        )
    return result
