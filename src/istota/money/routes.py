"""FastAPI router for the money web API.

The host application (istota) mounts ``router`` at its chosen prefix and
overrides ``require_auth`` via ``app.dependency_overrides`` so that the
session/cookie/OIDC concerns stay with the host. Per-user data config is
resolved per request through :func:`istota.money.resolve_for_user`,
fed by the istota config attached to ``request.app.state.istota_config``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import sqlite3
import threading

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute

from istota.money._loader import UserNotFoundError, resolve_for_user
from istota.money.cli import UserContext
from istota.money.config_store import FILING_STATUS_LABELS, FILING_STATUSES
from istota.money.core.categories import CATEGORY_FIELDS, TAG_FIELDS
from istota.money.core.tax_data import load_tax_rates
from istota.money.invoice_files import (
    DEFAULT_INVOICE_OUTPUT,
    NO_OUTPUT_TREE,
    invoice_output_parts,
    open_output_tree,
)
from istota.money.work import WorkStoreBlocked
from istota.webui.fd_response import fd_file_response
from istota.webui.request_guards import BodyError, read_bounded_body, read_bounded_upload
from istota.webui.router_stubs import require_auth, verify_origin

logger = logging.getLogger(__name__)

# Per-money-DB backfill locks (see _autoclass_lock). Process-local: the
# invariant they protect is cost, not correctness.
_AUTOCLASS_LOCKS: dict[str, threading.Lock] = {}
_AUTOCLASS_LOCKS_GUARD = threading.Lock()


# ---------------------------------------------------------------------------
# Auth dependency — host app overrides via app.dependency_overrides
# ---------------------------------------------------------------------------


def get_user_config(
    request: Request,
    user: dict = Depends(require_auth),
) -> UserContext:
    istota_config = getattr(request.app.state, "istota_config", None)
    try:
        return resolve_for_user(user["username"], istota_config)
    except UserNotFoundError:
        raise HTTPException(404, "user not configured")


def _resolve_today(request: Request, username: str):
    """Return today's date in the user's configured timezone.

    Estimated-tax payment quarters hinge on the date (e.g. the Q2 payment is due
    June 15). Resolving the quarter from the server's UTC clock pushed a
    Pacific-time user past the boundary a day early — on June 15 evening Pacific
    the server already saw June 16 and jumped to Q3. Use the user's own tz.
    """
    from istota.money._loader import user_today

    return user_today(username, getattr(request.app.state, "istota_config", None))


def _load_invoicing_config(user_ctx: UserContext):
    """Load invoicing config, preferring DB over the legacy TOML path."""
    from istota.money import config_store
    from istota.money.core.invoicing import parse_invoicing_config

    db_path = getattr(user_ctx, "db_path", None)
    if db_path is not None and config_store.has_invoicing_data(db_path):
        return config_store.load_invoicing(db_path)
    if user_ctx.invoicing_config_path and user_ctx.invoicing_config_path.exists():
        return parse_invoicing_config(user_ctx.invoicing_config_path)
    return None


def _load_tax_config(user_ctx: UserContext):
    """Load tax config, preferring DB over the legacy TOML path."""
    from istota.money import config_store
    from istota.money.core.tax import parse_tax_config

    db_path = getattr(user_ctx, "db_path", None)
    if db_path is not None and config_store.has_tax_data(db_path):
        return config_store.load_tax(db_path)
    if user_ctx.tax_config_path and user_ctx.tax_config_path.exists():
        return parse_tax_config(user_ctx.tax_config_path)
    return None


def _se_income_in_progress(ledger_path, config, months: int, today) -> dict | None:
    """Net SE income posted in the current month the projection leaves out.

    Informational, so a failed query drops the line and not the estimate.
    """
    from istota.money.core.tax import in_progress_month, query_se_income

    month = in_progress_month(config.tax_year, months, today)
    if month is None:
        return None
    try:
        amount = query_se_income(ledger_path, config, month, from_month=month)
    except Exception:
        return None
    if amount <= 0:
        return None
    return {"through": today.isoformat(), "amount": amount}


def _tax_inputs_view(config) -> dict:
    """The taxes page's inputs as stored, so it fills its fields from them."""
    from istota.money.config_store import earner_inputs_dict

    return {
        "you": earner_inputs_dict(config.you, "you"),
        "spouse": earner_inputs_dict(config.spouse, "spouse"),
        "federal_estimated_paid": config.federal_estimated_paid,
        "state_estimated_paid": config.state_estimated_paid,
    }


def _tax_ledger(user_ctx: UserContext) -> tuple[str | None, Path | None, str | None]:
    from istota.money import config_store

    if user_ctx.db_path is None:
        return None, None, "no_tax_ledger"
    return config_store.resolve_tax_ledger(user_ctx.db_path, user_ctx.ledgers)


def _tax_estimate_answer(
    request: Request,
    username: str,
    user_ctx: UserContext,
    ledger: str | None,
    *,
    quarter: int | None,
    year: int | None,
):
    """The estimate from the stored config, with the tax ledger's SE income as yours.

    What both estimate routes answer with. SE income comes from the tax ledger
    alone, whatever ledger the page has selected; ``ledger``, when a client
    still sends one, must name it. The spouse counts only on a joint return;
    their stored figures are in ``inputs`` either way.
    """
    from dataclasses import replace

    from istota.money.core import tax as tax_core

    try:
        config = _load_tax_config(user_ctx)
    except Exception as e:
        return JSONResponse({"status": "error", "error": str(e)}, status_code=500)
    if config is None:
        return JSONResponse({"error": "no tax config"}, status_code=404)

    tax_name, tax_path, unavailable = _tax_ledger(user_ctx)
    if ledger and (tax_name is None or ledger.lower() != tax_name.lower()):
        where = f"the {tax_name} ledger" if tax_name else "no ledger"
        return JSONResponse({
            "status": "error",
            "error": f"SE income comes from the tax ledger, which is {where}",
        }, status_code=400)

    tax_year = year or config.tax_year
    today = _resolve_today(request, username)
    current_quarter = quarter or tax_core.payment_quarter_from_date(today, tax_year)
    months = tax_core.annualization_months(current_quarter, tax_year, today)

    se_income_ytd = 0.0
    se_income_in_progress = None
    uncounted = None
    if tax_path is not None:
        config_for_query = (
            replace(config, tax_year=tax_year) if tax_year != config.tax_year else config
        )
        try:
            se_income_ytd = tax_core.query_se_income(tax_path, config_for_query, months)
        except tax_core.UnconvertedCurrencyError as e:
            return JSONResponse({"status": "error", "error": str(e)}, status_code=422)
        except Exception as e:
            # Read as zero income, a failed query looked like no self-employment.
            logger.warning("money_tax_se_query_failed error=%s", type(e).__name__)
            return JSONResponse({
                "status": "error",
                "error": f"SE income could not be read from the {tax_name} ledger",
            }, status_code=502)
        se_income_in_progress = _se_income_in_progress(
            tax_path, config_for_query, months, today,
        )
        try:
            uncounted = tax_core.se_accounts_view(tax_path, config, tax_year)["uncounted"]
        except Exception as e:
            # Informational, like the in-progress line.
            logger.warning("money_tax_accounts_unread error=%s", type(e).__name__)

    result = tax_core.estimate_quarterly_tax(
        you=replace(config.you, se_income_ytd=se_income_ytd),
        spouse=config.spouse if config.filing_status == "mfj" else None,
        federal_estimated_paid=config.federal_estimated_paid,
        state_estimated_paid=config.state_estimated_paid,
        filing_status=config.filing_status,
        tax_year=tax_year,
        prior_year_federal_tax=config.prior_year_federal_tax,
        prior_year_state_tax=config.prior_year_state_tax,
        prior_year_agi=config.prior_year_agi,
        prior_year_state_agi=config.prior_year_state_agi,
        enable_qbi=config.enable_qbi_deduction,
        current_quarter=current_quarter,
        income_months=months,
        config=config,
        state=config.state,
    )
    return {
        "status": "ok",
        **result.__dict__,
        "se_income_in_progress": se_income_in_progress,
        "se_income_ledger": tax_name,
        "se_income_available": tax_path is not None,
        "se_income_unavailable_reason": unavailable,
        "se_accounts_uncounted": uncounted,
        "inputs": _tax_inputs_view(config),
    }


def _resolve_user_ledger(user_ctx: UserContext, ledger_name: str | None):
    if not user_ctx.ledgers:
        return None
    if ledger_name:
        for entry in user_ctx.ledgers:
            if entry["name"].lower() == ledger_name.lower():
                return entry["path"]
        return None
    return user_ctx.ledgers[0]["path"]


def _with_imported_ids(user_ctx: UserContext, ledger_name: str | None, rows: list) -> list:
    """Each row with ``imported_id``: the stored import booked as that entry, or null.

    Entry ids are unique per ledger, so the booking is matched in this ledger
    only. A store that cannot be read leaves every row null, never the page.
    """
    from istota.money import db as money_db

    if not user_ctx.ledgers or user_ctx.db_path is None:
        return rows
    name = ledger_name or user_ctx.ledgers[0]["name"]
    ids = [row.get("id") for row in rows if isinstance(row, dict) and row.get("id")]
    found: dict[str, int] = {}
    if ids:
        marks = ",".join("?" * len(ids))
        try:
            with money_db.get_db(user_ctx.db_path) as conn:
                for entry_id, txn_id in conn.execute(
                    "SELECT entry_id, transaction_id FROM money_bookings "
                    f"WHERE ledger = ? AND entry_id IN ({marks})",
                    (name.lower(), *ids),
                ):
                    found[entry_id] = txn_id
        except sqlite3.Error as exc:
            logger.warning("money_imported_ids_unread error=%s", type(exc).__name__)
    out = []
    for row in rows:
        if isinstance(row, dict):
            row = {**row, "imported_id": found.get(row.get("id"))}
        out.append(row)
    return out


def _with_paid_invoices(user_ctx: UserContext, ledger_name: str | None, rows: list) -> list:
    """Each row with ``paid_invoice``: the invoice its entry settled, or null
    (ISSUE-1285). Matched in this ledger only; an unreadable store leaves null."""
    from istota.money import db as money_db

    if not user_ctx.ledgers or user_ctx.db_path is None:
        return rows
    name = (ledger_name or user_ctx.ledgers[0]["name"]).lower()
    ids = [row.get("id") for row in rows if isinstance(row, dict) and row.get("id")]
    found: dict[str, str] = {}
    if ids:
        marks = ",".join("?" * len(ids))
        try:
            with money_db.get_db(user_ctx.db_path) as conn:
                for entry_id, number in conn.execute(
                    "SELECT ledger_txn_id, invoice_number FROM invoice_payment_matches "
                    f"WHERE status = 'settled' AND lower(ledger) = ? AND ledger_txn_id IN ({marks})",
                    (name, *ids),
                ):
                    found[entry_id] = number
        except sqlite3.Error as exc:
            logger.warning("money_paid_invoices_unread error=%s", type(exc).__name__)
    return [
        {**row, "paid_invoice": found.get(row.get("id"))} if isinstance(row, dict) else row
        for row in rows
    ]


# ---------------------------------------------------------------------------
# Router — caller chooses the prefix
# ---------------------------------------------------------------------------


class _MoneyRoute(APIRoute):
    """Answers a blocked work log import with 503 and the CLI's error text.

    Any route can reach the work store, directly or through invoicing and
    review helpers, so this sits on the router rather than in each handler.
    """

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def guarded(request: Request):
            try:
                return await handler(request)
            except WorkStoreBlocked as exc:
                return JSONResponse({"status": "error", "error": str(exc)}, status_code=503)

        return guarded


router = APIRouter(route_class=_MoneyRoute)


@router.get("/me")
async def api_me(user: dict = Depends(require_auth)):
    return {
        "username": user["username"],
        "display_name": user.get("display_name", user["username"]),
    }


@router.get("/accounts")
async def api_accounts(
    request: Request,
    ledger: str | None = None,
    year: int | None = None,
    year_totals: bool = False,
    user: dict = Depends(require_auth),
    user_ctx: UserContext = Depends(get_user_config),
):
    """Return account tree with balances for the authenticated user.

    With ``year``, balance-sheet accounts are their balance at the year's end
    and income and expenses the year's total (ISSUE-1233). ``year_totals``
    sums only the year's postings instead, for every account, and lists only
    accounts posted to: what the taxes settings preview matches against.
    The statements' answer also carries each account in the ledger's
    operating currency when it holds another (`ledger.account_statement`).
    """
    from istota.money.core.ledger import YearOutOfRange, account_statement
    from istota.money.core.ledger_reader import read_ledger

    ledger_path = _resolve_user_ledger(user_ctx, ledger)
    if not ledger_path:
        return JSONResponse({"error": "ledger not found"}, status_code=404)

    if year and year_totals:
        bql = f"SELECT account, sum(position) WHERE year = {int(year)} GROUP BY account ORDER BY account"

        def read():
            with read_ledger(ledger_path) as reader:
                return reader.query(bql)

        try:
            rows = await asyncio.to_thread(read)
        except ValueError as e:
            return JSONResponse({"status": "error", "error": str(e)}, status_code=500)
        return {"status": "ok", "accounts": rows}

    try:
        return await asyncio.to_thread(
            account_statement, ledger_path, year or None, today=_resolve_today(request, user["username"]),
        )
    except YearOutOfRange as e:
        return JSONResponse({"status": "error", "error": str(e)}, status_code=400)
    except ValueError as e:
        return JSONResponse({"status": "error", "error": str(e)}, status_code=500)


@router.get("/transactions")
async def api_transactions(
    ledger: str | None = None,
    account: str | None = None,
    exact_account: str | None = None,
    year: int | None = None,
    filter: str | None = None,
    page: int = 1,
    per_page: int = 100,
    user_ctx: UserContext = Depends(get_user_config),
):
    """Income and Expenses postings, or one account's.

    With no account, a ledger set to show transfers also lists each entry that
    has neither, as one row marked ``transfer``. ``transfers_hidden`` says the
    ledger's setting left them out. ``filter`` is plain text or ``#tag``;
    ``account`` is a regular expression and ``exact_account`` a name.
    """
    from istota.money import config_store
    from istota.money.core.ledger import search_transactions

    ledger_path = _resolve_user_ledger(user_ctx, ledger)
    if not ledger_path:
        return JSONResponse({"error": "ledger not found"}, status_code=404)
    if account:
        try:
            re.compile(account)
        except (re.error, OverflowError, RecursionError):
            return JSONResponse(
                {"status": "error", "error": "account is not a valid regular expression"},
                status_code=400,
            )

    def read():
        show_transfers = config_store.shows_transfers(
            user_ctx.db_path, ledger or user_ctx.ledgers[0]["name"],
        )
        rows = search_transactions(
            ledger_path, filter, account=account, exact_account=exact_account, year=year,
            show_transfers=show_transfers,
        )
        total = len(rows)
        start = (page - 1) * per_page
        end = start + per_page
        page_rows = _with_paid_invoices(
            user_ctx, ledger, _with_imported_ids(user_ctx, ledger, rows[start:end]),
        )
        return {
            "status": "ok",
            "transactions": page_rows,
            "total": total,
            "page": page,
            "per_page": per_page,
            "transfers_hidden": not (show_transfers or account or exact_account),
        }

    try:
        return await asyncio.to_thread(read)
    except ValueError as e:
        return JSONResponse({"status": "error", "error": str(e)}, status_code=500)


@router.get("/postings")
async def api_postings(
    date: str,
    payee: str = "",
    narration: str = "",
    account: str = "",
    position: str = "",
    ledger: str | None = None,
    user_ctx: UserContext = Depends(get_user_config),
):
    from datetime import date as calendar_date

    from istota.money.core.ledger import bql_equals
    from istota.money.core.ledger_reader import read_ledger

    ledger_path = _resolve_user_ledger(user_ctx, ledger)
    if not ledger_path:
        return JSONResponse({"error": "ledger not found"}, status_code=404)
    try:
        day = calendar_date.fromisoformat(date)
    except ValueError:
        return JSONResponse({"status": "error", "error": "invalid date"}, status_code=400)

    conditions = [f"date = {day.isoformat()}"]
    if payee:
        conditions.append(bql_equals("payee", payee))
    if narration:
        conditions.append(bql_equals("narration", narration))

    where = " WHERE " + " AND ".join(conditions)
    need_grouping = bool(account and position)
    select_cols = (
        "account, position, filename, entry_meta('lineno') as txn_line"
        if need_grouping else "account, position"
    )
    bql = f"SELECT {select_cols}{where} ORDER BY account"

    def read():
        with read_ledger(ledger_path) as reader:
            return reader.query(bql)

    try:
        rows = await asyncio.to_thread(read)
        if need_grouping:
            from collections import defaultdict
            groups: dict[tuple, list] = defaultdict(list)
            for row in rows:
                key = (row.get("filename", ""), row.get("txn_line", ""))
                groups[key].append({"account": row["account"], "position": row["position"]})
            for postings in groups.values():
                if any(
                    p["account"].strip() == account.strip()
                    and p["position"].strip() == position.strip()
                    for p in postings
                ):
                    return {"status": "ok", "postings": postings}
        return {"status": "ok", "postings": rows}
    except ValueError as e:
        return JSONResponse({"status": "error", "error": str(e)}, status_code=500)


@router.post("/transactions/update")
async def api_transaction_update(
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Edit a transaction in place, located by its stable ``id:`` metadata.

    Body: ``{id, old_account, old_position, new_date?, new_payee?,
    new_narration?, new_account?, new_position?, ledger?}``. Re-validated with
    ``bean-check``; an edit that produces an invalid ledger is rolled back and
    surfaced as a 422.
    """
    from istota.money.core.edit import edit_transaction

    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}

    txn_id = (body.get("id") or "").strip()
    if not txn_id:
        return JSONResponse(
            {"status": "error", "error": "missing transaction id"}, status_code=400
        )

    ledger_path = _resolve_user_ledger(user_ctx, body.get("ledger"))
    if not ledger_path:
        return JSONResponse({"status": "error", "error": "ledger not found"}, status_code=404)

    result = await asyncio.to_thread(
        edit_transaction,
        ledger_path,
        txn_id,
        old_account=body.get("old_account"),
        old_position=body.get("old_position"),
        new_date=body.get("new_date"),
        new_payee=body.get("new_payee"),
        new_narration=body.get("new_narration"),
        new_account=body.get("new_account"),
        new_position=body.get("new_position"),
    )

    if result.get("status") == "ok":
        return result
    error = (result.get("error") or "").lower()
    if "not found" in error:
        return JSONResponse(result, status_code=404)
    # Validation failure (rolled back) or bad posting selector.
    return JSONResponse(result, status_code=422)


@router.get("/report/{report_type}")
async def api_report(
    request: Request,
    report_type: str,
    ledger: str | None = None,
    year: int | None = None,
    user: dict = Depends(require_auth),
    user_ctx: UserContext = Depends(get_user_config),
):
    from istota.money.core.ledger import report

    if report_type not in ("income-statement", "balance-sheet", "cash-flow"):
        return JSONResponse({"error": "unknown report type"}, status_code=400)

    ledger_path = _resolve_user_ledger(user_ctx, ledger)
    if not ledger_path:
        return JSONResponse({"error": "ledger not found"}, status_code=404)

    try:
        return await asyncio.to_thread(
            report, ledger_path, report_type, year, today=_resolve_today(request, user["username"]),
        )
    except ValueError as e:
        return JSONResponse({"status": "error", "error": str(e)}, status_code=500)


@router.get("/check")
async def api_check(
    ledger: str | None = None,
    user_ctx: UserContext = Depends(get_user_config),
):
    from istota.money.core.ledger import check

    ledger_path = _resolve_user_ledger(user_ctx, ledger)
    if not ledger_path:
        return JSONResponse({"error": "ledger not found"}, status_code=404)

    try:
        return await asyncio.to_thread(check, ledger_path)
    except ValueError as e:
        return JSONResponse({"status": "error", "error": str(e)}, status_code=500)


@router.get("/ledgers")
async def api_ledgers(user_ctx: UserContext = Depends(get_user_config)):
    """The header's list: the user's order, archived ledgers left out.

    An archived ledger still resolves by name (``?ledger=``) elsewhere.
    """
    from istota.money import config_store

    if user_ctx.db_path is None:
        return {"ledgers": [e["name"] for e in user_ctx.ledgers]}
    archived = config_store.archived_ledgers(user_ctx.db_path)
    ordered = config_store.order_ledgers(user_ctx.db_path, user_ctx.ledgers)
    return {"ledgers": [e["name"] for e in ordered if e["name"].lower() not in archived]}


@router.get("/clients")
async def api_clients(user_ctx: UserContext = Depends(get_user_config)):
    try:
        config = _load_invoicing_config(user_ctx)
    except Exception as e:
        return JSONResponse({"status": "error", "error": str(e)}, status_code=500)
    if config is None:
        return {"status": "ok", "clients": []}

    clients = []
    for key, c in config.clients.items():
        entity = config.companies.get(c.entity or config.default_entity, config.company)
        clients.append({
            "key": key,
            "name": c.name,
            "email": c.email,
            "address": c.address,
            "terms": c.terms,
            "entity": c.entity or config.default_entity,
            "entity_name": entity.name,
            "schedule": c.schedule,
            "schedule_day": c.schedule_day,
            "ar_account": c.ar_account or config.default_ar_account,
        })
    return {"status": "ok", "clients": clients}


def _invoice_output(config) -> str:
    """The config's ``invoice_output``, or the default when it sets none."""
    if config is not None and getattr(config, "invoice_output", None):
        return config.invoice_output
    return DEFAULT_INVOICE_OUTPUT


def _invoice_output_dir(data_dir: Path, config) -> Path | None:
    """Where generation writes the PDFs, or None when ``invoice_output`` leaves ``data_dir``."""
    parts = invoice_output_parts(_invoice_output(config))
    return data_dir.joinpath(*parts) if parts is not None else None


def _output_tree(user_ctx: UserContext, config):
    """The pinned output tree for this user, as a context manager yielding it or None."""
    return open_output_tree(user_ctx.user_root, user_ctx.data_dir, _invoice_output(config))


def _invoice_pdf_flags(records, tree) -> dict[str, bool]:
    """Whether each invoice's PDF is on disk, by number, read from the pinned tree.

    The download's answer, from the download's walk: a stored ``pdf_path`` in
    the tree must name a regular file there, and any other row is looked up
    by name. The tree is listed at most once per call: on a slow mount a glob
    per invoice was the cost of the whole page.
    """
    from istota.money.core.invoicing import parse_invoice_number

    flags: dict[str, bool] = {}
    names: set[tuple[str, str]] | None = None
    for record in records:
        if tree is None:
            flags[record.number] = False
            continue
        if names is None:
            names = set(_invoice_pdf_names(tree))
        stored = tree.stored_parts(record.pdf_path)
        if stored is not None:
            flags[record.number] = stored in names
            continue
        number = None if record.series_key else parse_invoice_number(record.number)
        prefix = f"Invoice-{number:06d}-" if number is not None else None
        flags[record.number] = prefix is not None and any(
            name.startswith(prefix) for _, name in names
        )
    return flags


def _invoice_pdf_names(tree) -> list[tuple[str, str]]:
    """Every ``(year, name)`` regular PDF in the pinned tree, read once."""
    return tree.pdf_names()


def _legacy_currency_entries(data_dir: Path, records) -> dict[str, list]:
    """Work entries by invoice, for the rows whose currency resolves from them.

    Only a row stored with neither a currency nor an entity needs its entries
    (``invoicing.record_currency``); the store is read once, and not at all
    when there is none.
    """
    from istota.money.work import load_work_entries

    if not any(not record.currency and not record.entity for record in records):
        return {}
    by_invoice: dict[str, list] = {}
    for entry in load_work_entries(data_dir):
        if entry.invoice:
            by_invoice.setdefault(entry.invoice, []).append(entry)
    return by_invoice


@router.get("/invoices")
async def api_invoices(
    client: str | None = None,
    show_all: bool = False,
    include_voided: bool = True,
    user_ctx: UserContext = Depends(get_user_config),
):
    from istota.money import db
    from istota.money.core.invoicing import invoice_summary
    from istota.money.invoice_review import list_reviews
    from istota.money.work import list_invoices

    data_dir = user_ctx.data_dir
    if not data_dir:
        return {"status": "ok", "invoices": [], "invoice_count": 0, "outstanding_count": 0, "payment_reviews": []}

    try:
        config = _load_invoicing_config(user_ctx)
    except Exception as e:
        return JSONResponse({"status": "error", "error": str(e)}, status_code=500)
    if config is None:
        return {"status": "ok", "invoices": [], "invoice_count": 0, "outstanding_count": 0, "payment_reviews": []}

    from istota.money.invoice_review import payments_by_invoice

    with db.get_db(user_ctx.db_path) as conn:
        matches = list_reviews(conn, config, data_dir, show_all=True)
    payments = payments_by_invoice(matches)
    reviews = [row for row in matches if row["status"] == "review" and row["candidate_details"]]
    auto_settled = {
        row["invoice_number"]: row["txn_date"] for row in matches
        if row["status"] == "settled" and row["decided_by"] == "auto"
    }

    records = [
        record
        for record in list_invoices(data_dir, client=client, include_voided=include_voided)
        if record.status != "paid" or show_all
    ]
    with _output_tree(user_ctx, config) as tree:
        has_pdf = _invoice_pdf_flags(records, tree)
    legacy_entries = _legacy_currency_entries(data_dir, records)
    invoices = []
    for record in records:
        invoice_info = invoice_summary(record, config, legacy_entries.get(record.number, ()))
        invoice_info["has_pdf"] = has_pdf[record.number]
        paid_date = invoice_info.get("paid_date")
        if paid_date and auto_settled.get(record.number) == paid_date:
            invoice_info["paid_by_sync_date"] = auto_settled[record.number]
        invoice_info["payment"] = payments.get(record.number) if record.status == "paid" else None
        invoices.append(invoice_info)

    outstanding = [i for i in invoices if i["status"] == "outstanding"]
    return {
        "status": "ok",
        "invoice_count": len(invoices),
        "outstanding_count": len(outstanding),
        "invoices": invoices,
        "payment_reviews": reviews,
    }


@router.get("/business-settings")
async def api_business_settings(user_ctx: UserContext = Depends(get_user_config)):
    try:
        config = _load_invoicing_config(user_ctx)
    except Exception as e:
        return JSONResponse({"status": "error", "error": str(e)}, status_code=500)
    if config is None:
        # `null`, not `{}`: the settings page branches on falsiness to render
        # its "no invoicing configuration" empty state, and `{}` is truthy in
        # JS — so an empty object rendered a card full of `undefined`s and the
        # empty-state branch could never fire.
        return {"status": "ok", "entities": [], "services": [], "defaults": None}

    entities = [{**_company_to_dict(c), "key": key} for key, c in config.companies.items()]
    services = [{**_service_to_dict(s), "key": key} for key, s in config.services.items()]

    defaults = {
        "currency": config.currency,
        "default_entity": config.default_entity,
        "default_ar_account": config.default_ar_account,
        "default_bank_account": config.default_bank_account,
        "invoice_output": config.invoice_output,
        "next_invoice_number": config.next_invoice_number,
        "notifications": config.notifications,
        "days_until_overdue": config.days_until_overdue,
    }
    return {"status": "ok", "entities": entities, "services": services, "defaults": defaults}


@router.get("/invoice-details")
async def api_invoice_details(
    invoice_number: str,
    user_ctx: UserContext = Depends(get_user_config),
):
    from istota.money.core.invoicing import line_snapshots, record_currency
    from istota.money.work import get_invoice, load_work_entries

    data_dir = user_ctx.data_dir
    if not data_dir:
        return JSONResponse({"error": "no data dir"}, status_code=404)

    try:
        config = _load_invoicing_config(user_ctx)
    except Exception as e:
        return JSONResponse({"status": "error", "error": str(e)}, status_code=500)
    if config is None:
        return JSONResponse({"error": "no invoicing config"}, status_code=404)

    # By the invoice's own lines, active or not: a voided invoice still lists
    # the work it billed.
    record = get_invoice(data_dir, invoice_number)
    if record is None:
        return JSONResponse({"error": "invoice not found"}, status_code=404)
    by_uid = {e.uid: e for e in load_work_entries(data_dir)}
    entries = [by_uid[uid] for uid in record.entry_uids if uid in by_uid]
    if not entries:
        return JSONResponse({"error": "invoice not found"}, status_code=404)

    # Each line as issued (ISSUE-1230). A line with no stored snapshot (an
    # invoice issued before them) is recomputed at today's rates, or left out
    # when its service is gone, and the response says so either way; the
    # total stays the one issued.
    missing = [e for e in entries if e.uid not in record.issued_lines]
    current = line_snapshots(missing, config.services)
    items = []
    ordered = [e for e in entries if e.service != "_manual"]
    ordered += [e for e in entries if e.service == "_manual"]
    for e in ordered:
        if e.uid in record.issued_lines:
            items.append(record.issued_lines[e.uid])
        elif e.uid in current:
            items.append(current[e.uid])

    return {
        "status": "ok",
        "invoice_number": invoice_number,
        "currency": record_currency(record, config, entries),
        "items": items,
        "lines_at_current_rates": bool(missing),
    }


@router.post("/invoices/review/{ledger_txn_id}/settle")
async def api_invoice_review_settle(
    ledger_txn_id: str,
    request: Request,
    user: dict = Depends(require_auth),
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    from istota.money.invoice_review import settle_payment_review
    from istota.notifications.resolvers.invoice_match import close_for_match

    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        return _error("invalid JSON body", 400)
    if not isinstance(body, dict) or not isinstance(body.get("invoice_number"), str):
        return _error("invoice_number is required", 400)
    config = _load_invoicing_config(user_ctx)
    if config is None:
        return _error("no invoicing config", 400)
    try:
        result = settle_payment_review(
            user_ctx.db_path, user_ctx.data_dir, config, ledger_txn_id, body["invoice_number"],
        )
    except ValueError as exc:
        return _error(str(exc), 400)
    close_for_match(request.app.state.istota_config.db_path, user["username"], ledger_txn_id)
    return result


@router.get("/invoices/{invoice_number:path}/payment-candidates")
async def api_invoice_payment_candidates(
    invoice_number: str,
    user_ctx: UserContext = Depends(get_user_config),
):
    """Credits that could pay an open invoice, nearest its total first (ISSUE-1285)."""
    from istota.money.invoice_review import payment_candidates

    config = _load_invoicing_config(user_ctx)
    if config is None or not user_ctx.data_dir:
        return _error("no invoicing config", 400)
    try:
        return payment_candidates(
            config, user_ctx.data_dir, user_ctx.db_path, user_ctx.ledgers, invoice_number,
        )
    except LookupError as exc:
        return _error(str(exc), 404)
    except ValueError as exc:
        return _error(str(exc), 409)


@router.post("/invoices/{invoice_number:path}/match")
async def api_invoice_match(
    invoice_number: str,
    request: Request,
    user: dict = Depends(require_auth),
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Mark an invoice paid by a ledger credit the user chose, with a match row.

    Posts nothing to the ledger. Refuses a credit that already paid an
    invoice, or whose amount is not the invoice's total.
    """
    from istota.money.invoice_review import link_payment
    from istota.notifications.resolvers.invoice_match import close_for_match

    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        return _error("invalid JSON body", 400)
    if not isinstance(body, dict) or not isinstance(body.get("ledger_txn_id"), str):
        return _error("ledger_txn_id is required", 400)
    config = _load_invoicing_config(user_ctx)
    if config is None or not user_ctx.data_dir:
        return _error("no invoicing config", 400)
    try:
        result = link_payment(
            user_ctx.db_path, user_ctx.data_dir, config, user_ctx.ledgers,
            invoice_number, body["ledger_txn_id"],
        )
    except LookupError as exc:
        return _error(str(exc), 404)
    except ValueError as exc:
        return _error(str(exc), 409)
    istota_config = getattr(request.app.state, "istota_config", None)
    if istota_config is not None:
        close_for_match(istota_config.db_path, user["username"], body["ledger_txn_id"])
    return result


@router.get("/transactions/{ledger_txn_id}/invoice-candidates")
async def api_transaction_invoice_candidates(
    ledger_txn_id: str,
    ledger: str | None = None,
    user_ctx: UserContext = Depends(get_user_config),
):
    """Open invoices a credit could pay, or the one it already paid (ISSUE-1285)."""
    from istota.money.invoice_review import invoice_candidates

    config = _load_invoicing_config(user_ctx)
    if config is None or not user_ctx.data_dir or not user_ctx.ledgers:
        return _error("no invoicing config", 400)
    try:
        return invoice_candidates(
            config, user_ctx.data_dir, user_ctx.db_path, user_ctx.ledgers,
            ledger or user_ctx.ledgers[0]["name"], ledger_txn_id,
        )
    except LookupError as exc:
        return _error(str(exc), 404)


@router.post("/invoices/review/{ledger_txn_id}/dismiss")
async def api_invoice_review_dismiss(
    ledger_txn_id: str,
    request: Request,
    user: dict = Depends(require_auth),
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    from istota.money.invoice_review import dismiss_payment_review
    from istota.notifications.resolvers.invoice_match import close_for_match

    try:
        result = dismiss_payment_review(user_ctx.db_path, ledger_txn_id)
    except ValueError as exc:
        return _error(str(exc), 400)
    close_for_match(request.app.state.istota_config.db_path, user["username"], ledger_txn_id)
    return result


@router.post("/invoices/{invoice_number:path}/mark-paid")
async def api_invoice_mark_paid(
    invoice_number: str,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Record payment for an invoice (sets paid_date on its work entries).

    Web-level toggle only — sets paid_date, does not post a bank payment
    transaction to the ledger, which ``invoice paid`` does.
    """
    from datetime import date

    from istota.money.work import (
        get_entries_for_invoice,
        mark_paid,
    )

    data_dir = user_ctx.data_dir
    if not data_dir:
        return JSONResponse({"status": "error", "error": "no data dir"}, status_code=404)

    if not get_entries_for_invoice(data_dir, invoice_number):
        return JSONResponse({"status": "error", "error": "invoice not found"}, status_code=404)

    try:
        body = await request.json()
    except Exception:
        body = {}
    paid_date = (body or {}).get("paid_date") or date.today().isoformat()

    count = mark_paid(data_dir, invoice_number, paid_date)
    return {
        "status": "ok",
        "invoice_number": invoice_number,
        "paid_date": paid_date,
        "count": count,
    }


@router.post("/invoices/{invoice_number:path}/mark-pending")
async def api_invoice_mark_pending(
    invoice_number: str,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Un-pay an invoice, the same as ``invoice unpaid``.

    ``booking`` says what became of the income a recorded payment booked.
    """
    from istota.money import db
    from istota.money.core.edit import LedgerLocked
    from istota.money.core.invoicing import InvoiceIssueBusy
    from istota.money.invoice_payment import reopen_invoice
    from istota.money.work import get_entries_for_invoice

    data_dir = user_ctx.data_dir
    if not data_dir:
        return JSONResponse({"status": "error", "error": "no data dir"}, status_code=404)

    if not get_entries_for_invoice(data_dir, invoice_number):
        return JSONResponse({"status": "error", "error": "invoice not found"}, status_code=404)

    def run():
        with db.get_db(user_ctx.db_path) as conn:
            return reopen_invoice(conn, data_dir, invoice_number, user_ctx.ledgers)

    try:
        count, booking = await asyncio.to_thread(run)
    except (InvoiceIssueBusy, LedgerLocked) as exc:
        return _error(str(exc), 503)
    return {"status": "ok", "invoice_number": invoice_number, "count": count, "booking": booking}


@router.get("/invoices/{invoice_number:path}/pdf")
async def api_invoice_pdf(
    invoice_number: str,
    user_ctx: UserContext = Depends(get_user_config),
):
    """Stream the generated PDF for an invoice, or 404 if not on disk."""
    data_dir = user_ctx.data_dir
    if not data_dir:
        return JSONResponse({"status": "error", "error": "no data dir"}, status_code=404)

    # Prefer the invoicing config's output dir; fall back to the conventional
    # location. config.invoice_output defaults to "invoices/generated".
    config = None
    try:
        config = _load_invoicing_config(user_ctx)
    except Exception:
        # Fall back to the default location, but make the miss visible — a
        # custom invoice_output we couldn't read would otherwise 404 silently.
        logger.warning(
            "invoice pdf: could not load invoicing config for %s, using default output dir",
            invoice_number,
            exc_info=True,
        )

    opened = await asyncio.to_thread(_open_invoice_pdf, user_ctx, config, invoice_number)
    if opened is None:
        return JSONResponse({"status": "error", "error": "pdf not found"}, status_code=404)

    fd, name = opened
    return fd_file_response(fd, filename=name, media_type="application/pdf")


def _open_invoice_pdf(user_ctx: UserContext, config, invoice_number: str) -> tuple[int, str] | None:
    """An fd on the invoice's PDF in the pinned output tree, and its name, or None.

    The row's stored ``pdf_path`` first, as the void route looks, then
    ``find_invoice_pdf``'s lookup by name. The caller owns the fd.
    """
    from istota.money.core.invoicing import parse_invoice_number
    from istota.money.work import get_invoice

    try:
        record = get_invoice(user_ctx.data_dir, invoice_number)
    except Exception:
        logger.warning("invoice pdf: could not read the invoice row", exc_info=True)
        record = None
    stored = record.pdf_path if record is not None else None
    # The exact number first (a series number has no by-name lookup), then
    # the legacy INV- lookup for a row that names no PDF.
    number = parse_invoice_number(invoice_number)
    if record is not None and record.series_key:
        number = None
    if number is None and not stored:
        return None
    with _output_tree(user_ctx, config) as tree:
        if tree is None:
            return None
        pdf = tree.find(number, stored)
        if pdf is None:
            return None
        fd = tree.open_pdf(pdf)
        return (fd, pdf.name) if fd is not None else None


async def _json_object_body(request: Request, *, empty_ok: bool) -> dict | None:
    """The request body as a dict, or None when it is not a JSON object."""
    raw = await request.body()
    if not raw.strip():
        return {} if empty_ok else None
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    return body if isinstance(body, dict) else None


def _invoice_row(user_ctx: UserContext, number: str, config) -> dict | None:
    """One invoice as ``GET /invoices`` lists it."""
    from istota.money.core.invoicing import invoice_summary
    from istota.money.work import get_invoice

    record = get_invoice(user_ctx.data_dir, number)
    if record is None:
        return None
    entries = _legacy_currency_entries(user_ctx.data_dir, [record]).get(number, ())
    row = invoice_summary(record, config, entries)
    with _output_tree(user_ctx, config) as tree:
        row["has_pdf"] = _invoice_pdf_flags([record], tree)[number]
    return row


_BAD_INVOICE_OUTPUT = "invoice_output must be a folder inside the money folder"


_PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def _coerce_generate_body(body: dict) -> tuple[dict, str | None]:
    """Validate ``POST /invoices/generate``'s body; ``(fields, error)``."""
    dry_run = body.get("dry_run")
    if not isinstance(dry_run, bool):
        return {}, "dry_run is required and must be a boolean"
    fields: dict = {"dry_run": dry_run}
    for key in ("period", "client", "entity"):
        value = body.get(key)
        if value is not None and not isinstance(value, str):
            return {}, f"invalid {key} — expected text"
        fields[key] = value or None
    if fields["period"] and not _PERIOD_RE.match(fields["period"]):
        return {}, "invalid period — expected YYYY-MM"
    uids = body.get("entry_uids")
    if uids is not None:
        # An empty list would fall through to "bill everything unbilled".
        if not isinstance(uids, list) or not uids or not all(
            isinstance(u, str) and u for u in uids
        ):
            return {}, "invalid entry_uids — expected a non-empty list of uids"
    fields["entry_uids"] = uids
    etags = body.get("etags")
    if etags is not None:
        if not isinstance(etags, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in etags.items()
        ):
            return {}, "invalid etags — expected an object of uid to etag"
    fields["etags"] = etags or {}
    return fields, None


@router.post("/invoices/generate")
async def api_invoices_generate(
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    user: dict = Depends(require_auth),
    _csrf: None = Depends(verify_origin),
):
    """Preview (``dry_run``) or issue invoices, the same as ``invoice generate``.

    When ``etags`` are given, every entry they name must still have that etag,
    or the answer is 409 with the stale uids and nothing is generated. No
    client is emailed by this or any other money path.
    """
    from istota.money.core.invoicing import (
        EntrySelectionError,
        InvoiceIssueBusy,
        InvoiceRecordError,
        InvoicesRefused,
        generate_invoices_for_period,
        invoice_issue_lock,
    )
    from istota.money.core.vat import InvoiceTaxError
    from istota.money.work import ensure_store, entry_etag, load_work_entries

    data_dir = user_ctx.data_dir
    if not data_dir:
        return _error("no data dir", 404)
    ensure_store(data_dir)

    body = await _json_object_body(request, empty_ok=False)
    if body is None:
        return _bad_body()
    fields, err = _coerce_generate_body(body)
    if err:
        return _error(err, 400)

    try:
        config = _load_invoicing_config(user_ctx)
    except Exception as exc:
        return _error(str(exc), 500)
    if config is None:
        return _error("no invoicing config", 400)
    output_dir = _invoice_output_dir(data_dir, config)
    if output_dir is None:
        return _error(_BAD_INVOICE_OUTPUT, 400)
    accounting_path = data_dir / config.accounting_path

    # The etag check and the issue are one step under the store's issuing lock.
    def run() -> list[dict] | JSONResponse:
        with invoice_issue_lock(data_dir):
            if fields["etags"]:
                current = {e.uid: entry_etag(e) for e in load_work_entries(data_dir) if e.uid}
                stale = [
                    uid for uid, etag in fields["etags"].items() if current.get(uid) != etag
                ]
                if stale:
                    return _error("work entries changed since they were read", 409, stale=stale)
            return generate_invoices_for_period(
                config=config, config_path=user_ctx.invoicing_config_path,
                accounting_path=accounting_path, data_dir=data_dir,
                period=fields["period"], client_filter=fields["client"],
                entity_filter=fields["entity"], dry_run=fields["dry_run"],
                invoice_output_dir=output_dir, db_path=user_ctx.db_path,
                record_schedule=True, entry_uids=fields["entry_uids"],
                user_root=user_ctx.user_root, nbp="NBP" in user_ctx.fx_sources,
            )

    refused: list[dict] = []
    try:
        results = await asyncio.to_thread(run)
    except InvoicesRefused as exc:
        if not fields["dry_run"]:
            return _refused_generation(request, user, user_ctx, config, exc)
        # A preview reports what issuing would refuse beside what it would issue.
        results, refused = exc.issued, exc.refused
    except EntrySelectionError as exc:
        return _error(str(exc), 404 if exc.code == "not_found" else 409)
    except InvoiceIssueBusy as exc:
        return _error(str(exc), 503)
    except InvoiceTaxError as exc:
        return _refused_generation(request, user, user_ctx, config, exc)
    except InvoiceRecordError as exc:
        return _error(str(exc), 500)
    if isinstance(results, JSONResponse):
        return results

    for summary in results:
        summary.pop("file", None)
    out = {
        "status": "ok",
        "dry_run": fields["dry_run"],
        "invoice_count": len(results),
        "total": round(sum(r["total"] for r in results), 2),
        "invoices": results,
        "notifications": "none",
    }
    if fields["dry_run"]:
        out["refused"] = refused
    if results and not fields["dry_run"]:
        _publish_exempt_limit(request, user, config, results)
        matching = _match_after_change(request, user, user_ctx)
        if matching:
            out["invoice_matching"] = matching
    return out


def _refused_generation(
    request: Request, user: dict, user_ctx: UserContext, config, exc,
) -> JSONResponse:
    """422 for a run refused on tax grounds: the code, every refusal, and what did issue."""
    issued = getattr(exc, "issued", [])
    _publish_exempt_limit(request, user, config, issued)
    for summary in issued:
        summary.pop("file", None)
    extra = {}
    matching = _match_after_change(request, user, user_ctx) if issued else {}
    if matching:
        extra["invoice_matching"] = matching
    return _error(
        exc.code, 422, detail=exc.message, refused=getattr(exc, "refused", []),
        invoices=issued, **extra,
    )


@router.post("/invoices/{invoice_number:path}/void")
async def api_invoice_void(
    invoice_number: str,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Void an invoice, the same as ``invoice void``.

    404 for an unknown invoice; 409 with ``code`` ``paid`` for a paid one
    without ``force``, or ``already_voided``; 400 for an unknown replacement.
    ``booking`` says what became of the income a recorded payment booked.
    """
    from istota.money.core.edit import LedgerLocked
    from istota.money.core.invoicing import InvoiceIssueBusy, void_invoice_with_cleanup
    from istota.money.work import VoidError, ensure_store

    data_dir = user_ctx.data_dir
    if not data_dir:
        return _error("no data dir", 404)
    ensure_store(data_dir)

    body = await _json_object_body(request, empty_ok=True)
    if body is None:
        return _bad_body()
    reason = body.get("reason") or ""
    replaced_by = body.get("replaced_by") or []
    force = body.get("force", False)
    delete_pdf = body.get("delete_pdf", False)
    if not isinstance(reason, str):
        return _error("invalid reason — expected text", 400)
    if not isinstance(replaced_by, list) or not all(isinstance(n, str) for n in replaced_by):
        return _error("invalid replaced_by — expected a list of invoice numbers", 400)
    if not isinstance(force, bool) or not isinstance(delete_pdf, bool):
        return _error("force and delete_pdf must be booleans", 400)

    try:
        config = _load_invoicing_config(user_ctx)
    except Exception:
        logger.warning("invoice void: could not load invoicing config", exc_info=True)
        config = None

    # The PDF is found, renamed and removed only through the pinned tree; with
    # no tree the invoice is still voided and its PDF left where it is.
    def run() -> dict:
        with _output_tree(user_ctx, config) as tree:
            return void_invoice_with_cleanup(
                data_dir, invoice_number,
                invoice_output_dir=None, output_tree=tree or NO_OUTPUT_TREE,
                reason=reason.strip(), replaced_by=replaced_by, force=force,
                delete_pdf=delete_pdf, ledgers=user_ctx.ledgers,
            )

    try:
        voided = await asyncio.to_thread(run)
    except (InvoiceIssueBusy, LedgerLocked) as exc:
        return _error(str(exc), 503)
    except VoidError as exc:
        status = {"not_found": 404, "unknown_replacement": 400}.get(exc.code, 409)
        return _error(str(exc), status, code=exc.code)

    return {
        "status": "ok",
        "invoice": _invoice_row(user_ctx, invoice_number, config),
        "entries_released": voided["entries_voided"],
        "booking": voided["booking"],
    }


@router.post("/invoices")
async def api_invoice_create(
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    user: dict = Depends(require_auth),
    _csrf: None = Depends(verify_origin),
):
    """Create a manual invoice from line items, the same as ``invoice create``."""
    from istota.money.core.invoicing import (
        InvoiceIssueBusy,
        InvoiceRecordError,
        create_manual_invoice,
    )
    from istota.money.core.vat import InvoiceTaxError
    from istota.money.work import ensure_store

    data_dir = user_ctx.data_dir
    if not data_dir:
        return _error("no data dir", 404)
    ensure_store(data_dir)

    body = await _json_object_body(request, empty_ok=False)
    if body is None:
        return _bad_body()
    client_key = body.get("client")
    entity = body.get("entity")
    items = body.get("items")
    if not isinstance(client_key, str) or not client_key.strip():
        return _error("client is required", 400)
    if entity is not None and not isinstance(entity, str):
        return _error("invalid entity — expected text", 400)
    if not isinstance(items, list) or not items:
        return _error("items must be a non-empty list", 400)

    try:
        config = _load_invoicing_config(user_ctx)
    except Exception as exc:
        return _error(str(exc), 500)
    if config is None:
        return _error("no invoicing config", 400)
    output_dir = _invoice_output_dir(data_dir, config)
    if output_dir is None:
        return _error(_BAD_INVOICE_OUTPUT, 400)

    def run() -> dict:
        return create_manual_invoice(
            config=config, data_dir=data_dir,
            accounting_path=data_dir / config.accounting_path,
            invoice_output_dir=output_dir,
            client_key=client_key.strip(), lines=items, entity=entity or None,
            db_path=user_ctx.db_path, config_path=user_ctx.invoicing_config_path,
            user_root=user_ctx.user_root, nbp="NBP" in user_ctx.fx_sources,
        )

    try:
        result = await asyncio.to_thread(run)
    except InvoiceIssueBusy as exc:
        return _error(str(exc), 503)
    except InvoiceTaxError as exc:
        return _error(exc.code, 422, detail=exc.message)
    except InvoiceRecordError as exc:
        return _error(str(exc), 500)
    except ValueError as exc:
        return _error(str(exc), 400)

    _publish_exempt_limit(request, user, config, [result])
    matching = _match_after_change(request, user, user_ctx)
    out = {
        "status": "ok",
        "invoice": _invoice_row(user_ctx, result["invoice_number"], config),
    }
    if result.get("exempt_limit"):
        out["exempt_limit"] = result["exempt_limit"]
    if matching:
        out["invoice_matching"] = matching
    return out


# =============================================================================
# Work entries
# =============================================================================

# Fields a client may set on create/update. Identity (``uid``) and the
# invoicing lifecycle (``invoice`` / ``invoice_date`` / ``paid_date``) are owned
# by the store and the invoicing path respectively — an edit form must not be
# able to stamp an invoice number, date it, or mark work paid.
_WORK_WRITABLE_FIELDS = (
    "date", "client", "service", "qty", "amount", "discount", "description", "entity",
    "separate",
)

_WORK_STATUSES = ("uninvoiced", "invoiced", "paid", "all")

# Free-text fields, and the subset that must carry an actual value. The store
# writes these into a TOML basic string, so a non-string here is a traceback
# rather than the documented error envelope.
_WORK_STRING_FIELDS = ("client", "service", "description", "entity")
_WORK_REQUIRED_STRING_FIELDS = ("client", "service")

# Control characters other than newline. The serializer escapes these now, but
# there's no legitimate reason for one to arrive in a work entry, and refusing
# at the boundary keeps the corruption class dead even if the escaping regresses.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")


def _work_row(
    entry,
    config,
    listed: set[str] | frozenset[str] = frozenset(),
    billed: dict[str, float] | None = None,
) -> dict:
    """Enrich a stored work entry into the web row shape.

    ``listed`` is the uids any invoice lists (``work.listed_entry_uids``):
    such an entry is not ``deletable`` even once its invoice is voided.

    ``computed_amount`` runs the same rate resolution invoice generation does
    (``entry_line_item``), so for an uninvoiced entry it is the number that
    will actually appear on the invoice. For an *invoiced* one it is the
    amount its invoice line stored at issue (``billed``, from
    ``work.billed_line_amounts``) and ``amount_as_billed`` is true; an entry
    on an invoice issued before line snapshots is still a reconstruction at
    today's rate, which the UI marks as such (ISSUE-1230).
    """
    from istota.money.core.invoicing import client_config_for, entry_line_item
    from istota.money.work import entry_etag

    warnings: list[str] = []
    if not entry.uid:
        warnings.append("no_uid")

    svc = config.services.get(entry.service) if config else None
    client_config = client_config_for(config, entry.client) if config else None
    if config is not None:
        if svc is None:
            warnings.append("unknown_service")
        if client_config is None:
            warnings.append("unknown_client")

    computed = None
    as_billed = bool(entry.invoice) and entry.uid in (billed or {})
    if as_billed:
        computed = round(billed[entry.uid], 2)
    elif svc is not None:
        computed = round(entry_line_item(entry, svc).amount, 2)

    return {
        "uid": entry.uid,
        "index": entry.id,
        "etag": entry_etag(entry),
        "date": entry.date.isoformat(),
        "client": entry.client,
        "client_name": client_config.name if client_config else entry.client,
        "service": entry.service,
        "service_name": svc.display_name if svc else entry.service,
        "service_type": svc.type if svc else "",
        "qty": entry.qty,
        "amount": entry.amount,
        "discount": entry.discount,
        "description": entry.description,
        "entity": entry.entity,
        "separate": entry.separate,
        "invoice": entry.invoice,
        "paid_date": entry.paid_date.isoformat() if entry.paid_date else None,
        "computed_amount": computed,
        "amount_as_billed": as_billed,
        "editable": bool(entry.uid) and not entry.invoice,
        "deletable": bool(entry.uid) and not entry.invoice and entry.uid not in listed,
        "warnings": warnings,
    }


def _work_totals(rows: list[dict]) -> dict:
    """Bucket counts for the toolbar summary.

    Computed over the client/period-filtered set but *before* the status
    filter, so "4 uninvoiced · $1,800" stays true while you're looking at the
    paid bucket.
    """
    uninvoiced = [r for r in rows if not r["invoice"]]
    return {
        "uninvoiced_count": len(uninvoiced),
        "uninvoiced_amount": round(sum(r["computed_amount"] or 0 for r in uninvoiced), 2),
        "invoiced_count": len([r for r in rows if r["invoice"]]),
        "paid_count": len([r for r in rows if r["paid_date"]]),
    }


def _work_config_or_none(user_ctx: UserContext):
    """Invoicing config for service/client resolution, or None if unreadable.

    A broken or absent config must not make work entries invisible — the
    entries are the record of work done. It only costs display names and
    computed amounts.
    """
    try:
        return _load_invoicing_config(user_ctx)
    except Exception as e:
        logger.warning("work_invoicing_config_unreadable error=%s", e)
        return None


def _work_entry_response(data_dir, uid: str, config) -> dict | None:
    """Re-read an entry by uid and render its row (fresh display index)."""
    from istota.money.work import billed_line_amounts, listed_entry_uids, load_work_entries

    for entry in load_work_entries(data_dir):
        if entry.uid and entry.uid == uid:
            return _work_row(
                entry, config, listed_entry_uids(data_dir), billed_line_amounts(data_dir),
            )
    return None


def _work_mutation_error(result, config, data_dir) -> JSONResponse:
    """Map a store mutation result onto the right status code.

    Each 409 carries a ``code`` (``invoiced``, ``on_voided_invoice``,
    ``conflict``) so a client can tell a stale etag from a refusal.
    """
    from istota.money.work import billed_line_amounts, listed_entry_uids

    if result.status == "not_found":
        return JSONResponse({"status": "error", "error": "entry not found"}, status_code=404)
    if result.status == "invoiced":
        return JSONResponse(
            {"status": "error", "error": "entry is invoiced", "code": "invoiced"},
            status_code=409,
        )
    if result.status == "on_voided_invoice":
        return JSONResponse(
            {
                "status": "error",
                "error": "entry is listed on a voided invoice",
                "code": "on_voided_invoice",
            },
            status_code=409,
        )
    if result.status == "conflict":
        row = (
            _work_row(
                result.entry, config, listed_entry_uids(data_dir), billed_line_amounts(data_dir),
            )
            if result.entry else None
        )
        return JSONResponse(
            {"status": "error", "error": "entry changed", "code": "conflict", "entry": row},
            status_code=409,
        )
    return JSONResponse(
        {"status": "error", "error": "no fields to update"}, status_code=400,
    )


def _coerce_work_fields(body: dict) -> tuple[dict, str | None]:
    """Pull the writable subset out of a request body, or return an error."""
    from datetime import datetime

    fields: dict = {}
    for key in _WORK_WRITABLE_FIELDS:
        if key not in body:
            continue
        fields[key] = body[key]

    if "date" in fields:
        raw = fields["date"]
        if not isinstance(raw, str):
            return {}, "invalid date"
        try:
            datetime.strptime(raw, "%Y-%m-%d")
        except ValueError:
            return {}, "invalid date format — use YYYY-MM-DD"

    for key in _WORK_STRING_FIELDS:
        if key not in fields:
            continue
        value = fields[key]
        if not isinstance(value, str):
            return {}, f"invalid {key}"
        if _CONTROL_CHARS_RE.search(value):
            return {}, f"invalid {key} — control characters are not allowed"
        if key in _WORK_REQUIRED_STRING_FIELDS:
            # Normalize here so create and update agree: a blank client was
            # refused on create and silently stored on update.
            value = value.strip()
            if not value:
                return {}, f"{key} is required"
        fields[key] = value

    for key in ("qty", "amount", "discount"):
        if key not in fields:
            continue
        value = fields[key]
        if value is None:
            # qty/amount are genuinely nullable ("this service doesn't use
            # one"); discount is not — a null there would break every amount
            # computation downstream, so read it as "no discount".
            if key == "discount":
                fields[key] = 0
            continue
        if isinstance(value, bool):
            return {}, f"invalid {key}"
        if not isinstance(value, (int, float)):
            try:
                value = float(value)
            except (TypeError, ValueError):
                return {}, f"invalid {key}"
        # NaN / ±inf reach here from a JSON literal, from float("inf"), and
        # from an overflowing "1e400" — all of which blow up in the
        # serializer's int() conversion rather than storing anything sane.
        if isinstance(value, float) and not math.isfinite(value):
            return {}, f"invalid {key}"
        fields[key] = value

    # A strict bool: 1, "true" or null here is a client bug, not a flag.
    if "separate" in fields and not isinstance(fields["separate"], bool):
        return {}, "invalid separate — expected true or false"

    return fields, None


@router.get("/work")
async def api_work_list(
    client: str | None = None,
    period: str | None = None,
    status: str = "all",
    user_ctx: UserContext = Depends(get_user_config),
):
    """List work entries, enriched with display names and computed amounts."""
    from istota.money.work import billed_line_amounts, listed_entry_uids, load_work_entries

    if status not in _WORK_STATUSES:
        return JSONResponse(
            {"status": "error", "error": f"unknown status: {status}"}, status_code=400,
        )

    data_dir = user_ctx.data_dir
    if not data_dir:
        return {"status": "ok", "entries": [], "totals": _work_totals([])}

    config = _work_config_or_none(user_ctx)
    entries = load_work_entries(data_dir)
    if client:
        wanted = client.lower()
        entries = [e for e in entries if e.client.lower() == wanted]
    if period:
        entries = [e for e in entries if e.date.isoformat().startswith(period)]

    listed = listed_entry_uids(data_dir)
    billed = billed_line_amounts(data_dir)
    rows = [_work_row(e, config, listed, billed) for e in entries]
    totals = _work_totals(rows)

    if status == "uninvoiced":
        rows = [r for r in rows if not r["invoice"]]
    elif status == "invoiced":
        rows = [r for r in rows if r["invoice"] and not r["paid_date"]]
    elif status == "paid":
        rows = [r for r in rows if r["paid_date"]]

    return {"status": "ok", "entries": rows, "totals": totals}


@router.get("/work/export")
async def api_work_export(
    format: str = "csv",
    year: int | None = Query(default=None, ge=1, le=9999),
    user_ctx: UserContext = Depends(get_user_config),
):
    """Download work entries and invoices as CSV or JSON (``money.work_export``)."""
    from istota.money import work_export

    if format not in work_export.EXPORT_FORMATS:
        return JSONResponse(
            {"status": "error", "error": "unknown format — expected csv or json"},
            status_code=400,
        )
    data_dir = user_ctx.data_dir
    if data_dir:
        export = work_export.collect(data_dir, year=year)
    else:
        export = work_export.WorkExport(Path("."), [], [], year)
    return Response(
        work_export.render(export, format),
        media_type=work_export.MEDIA_TYPES[format],
        headers={
            "Content-Disposition":
                f'attachment; filename="{work_export.filename(format, year)}"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/revenue-register")
async def api_revenue_register(
    request: Request,
    entity: str = Query(..., min_length=1, max_length=64),
    year: int | None = Query(default=None, ge=2000, le=2999),
    format: str = "json",
    user_ctx: UserContext = Depends(get_user_config),
    user: dict = Depends(require_auth),
):
    """A Polish entity's ryczałt revenue register, as JSON or as CSV in JPK_EWP's order.

    The same reading as ``istota money revenue-register``
    (``core/revenue_register.register_view``), except that it reads stored
    NBP rates only, where the CLI fetches a missing one, and that no ``year``
    is every year, with the exemption limit of the current one. 404 for an unknown
    entity, 400 for one without the ``PL`` jurisdiction.
    """
    from istota.money import db
    from istota.money.core import revenue_register as register
    from istota.money.work import ensure_store

    if format not in ("json", "csv"):
        return _error("unknown format — expected json or csv", 400)
    data_dir = user_ctx.data_dir
    if not data_dir:
        return _error("no data dir", 404)
    try:
        config = _load_invoicing_config(user_ctx)
    except Exception as exc:
        return _error(str(exc), 500)
    if config is None:
        return _error("no invoicing config", 400)
    try:
        register.register_entity(config, entity)
    except KeyError:
        return _error("unknown entity", 404)
    except ValueError as exc:
        return _error(str(exc), 400)
    this_year = _resolve_today(request, user["username"]).year

    nbp = "NBP" in user_ctx.fx_sources

    def read():
        with db.get_db(ensure_store(data_dir)) as conn:
            if format == "csv":
                return register.register_csv(
                    register.register_for(conn, config, entity, year, fetch=False, nbp=nbp),
                )
            return register.register_view(
                conn, config, entity, year, limit_year=this_year, fetch=False, nbp=nbp,
            )

    result = await asyncio.to_thread(read)
    if format == "csv":
        return Response(
            result, media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition":
                    f'attachment; filename="revenue-register-{entity}-{year or "all"}.csv"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
    return {"status": "ok", **result}


@router.post("/work")
async def api_work_create(
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Create a work entry."""
    from istota.money.core.ids import new_txn_id
    from istota.money.work import add_work_entry

    data_dir = user_ctx.data_dir
    if not data_dir:
        return JSONResponse({"status": "error", "error": "no data dir"}, status_code=404)

    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}

    fields, err = _coerce_work_fields(body)
    if err:
        return JSONResponse({"status": "error", "error": err}, status_code=400)

    # _coerce_work_fields has already stripped and non-empty-checked these;
    # what's left is the "absent from the body entirely" case.
    entry_date = fields.get("date")
    client_key = fields.get("client", "")
    service_key = fields.get("service", "")
    if not entry_date or not client_key or not service_key:
        return JSONResponse(
            {"status": "error", "error": "date, client and service are required"},
            status_code=400,
        )

    config = _work_config_or_none(user_ctx)
    # An entry whose service isn't configured is silently dropped at invoice
    # time — the work is recorded and never billed. Refuse it at the door.
    if config is not None and service_key not in config.services:
        return JSONResponse(
            {"status": "error", "error": f"unknown service: {service_key}"},
            status_code=400,
        )

    uid = new_txn_id()
    add_work_entry(
        data_dir,
        entry_date,
        client_key,
        service_key,
        qty=fields.get("qty"),
        amount=fields.get("amount"),
        discount=fields.get("discount") or 0,
        description=fields.get("description") or "",
        entity=fields.get("entity") or "",
        uid=uid,
        separate=fields.get("separate", False),
    )

    row = _work_entry_response(data_dir, uid, config)
    if row is None:
        return JSONResponse(
            {"status": "error", "error": "entry not readable after write"}, status_code=500,
        )
    return {"status": "ok", "entry": row}


@router.patch("/work/{uid}")
async def api_work_update(
    uid: str,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Update an uninvoiced work entry, addressed by its stable uid."""
    from istota.money.work import (
        billed_line_amounts, listed_entry_uids, update_work_entry_by_uid,
    )

    data_dir = user_ctx.data_dir
    if not data_dir:
        return JSONResponse({"status": "error", "error": "no data dir"}, status_code=404)

    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}

    fields, err = _coerce_work_fields(body)
    if err:
        return JSONResponse({"status": "error", "error": err}, status_code=400)
    if not fields:
        return JSONResponse(
            {"status": "error", "error": "no fields to update"}, status_code=400,
        )

    config = _work_config_or_none(user_ctx)
    service_key = fields.get("service")
    if service_key is not None and config is not None and service_key not in config.services:
        return JSONResponse(
            {"status": "error", "error": f"unknown service: {service_key}"},
            status_code=400,
        )

    result = update_work_entry_by_uid(
        data_dir, uid, expect_etag=body.get("etag") or None, **fields,
    )
    if not result.ok:
        return _work_mutation_error(result, config, data_dir)

    # The mutation result carries the entry re-read *inside* the write lock,
    # with a display index that already accounts for a date move. Re-reading
    # here instead would return None if the entry vanished in between, and the
    # declared client type has no null case.
    return {
        "status": "ok",
        "entry": _work_row(
            result.entry, config, listed_entry_uids(data_dir), billed_line_amounts(data_dir),
        ),
    }


@router.delete("/work/{uid}")
async def api_work_delete(
    uid: str,
    etag: str | None = None,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Delete an uninvoiced work entry, addressed by its stable uid."""
    from istota.money.work import remove_work_entry_by_uid

    data_dir = user_ctx.data_dir
    if not data_dir:
        return JSONResponse({"status": "error", "error": "no data dir"}, status_code=404)

    result = remove_work_entry_by_uid(data_dir, uid, expect_etag=etag or None)
    if not result.ok:
        return _work_mutation_error(result, _work_config_or_none(user_ctx), data_dir)
    return {"status": "ok", "uid": uid}


@router.get("/tax/estimate")
async def api_tax_estimate(
    request: Request,
    ledger: str | None = None,
    quarter: int | None = Query(None, ge=1, le=4),
    year: int | None = Query(None, ge=1900, le=2200),
    user: dict = Depends(require_auth),
    user_ctx: UserContext = Depends(get_user_config),
):
    # Parses the tax ledger and runs bean-query subprocesses: off the event loop.
    return await asyncio.to_thread(
        _tax_estimate_answer,
        request, user["username"], user_ctx, ledger, quarter=quarter, year=year,
    )


_TAX_ESTIMATE_INPUT_KEYS = ("you", "spouse", "federal_estimated_paid", "state_estimated_paid")
_TAX_ESTIMATE_BODY_KEYS = frozenset({*_TAX_ESTIMATE_INPUT_KEYS, "quarter", "year"})


@router.post("/tax/estimate")
async def api_tax_estimate_recalculate(
    request: Request,
    ledger: str | None = None,
    user: dict = Depends(require_auth),
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Store the taxes page's edited inputs, then answer as the GET does.

    Writes through `update_tax_inputs`, which touches only the keys given, so
    an edit on the page never rewrites the SE patterns or other settings.
    """
    from istota.money import config_store

    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"status": "error", "error": "expected an object"}, 400)
    unknown = sorted(set(body) - _TAX_ESTIMATE_BODY_KEYS)
    if unknown:
        return JSONResponse(
            {"status": "error", "error": f"unknown keys: {unknown}"}, 400,
        )
    for key, low, high in (
        ("quarter", 1, 4),
        ("year", config_store.TAX_YEAR_MIN, config_store.TAX_YEAR_MAX),
    ):
        value = body.get(key)
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int)
            or not low <= value <= high
        ):
            return JSONResponse(
                {"status": "error", "error": f"{key} must be a whole number from {low} to {high}"},
                400,
            )
    try:
        config_store.update_tax_inputs(
            user_ctx.db_path,
            **{k: body[k] for k in _TAX_ESTIMATE_INPUT_KEYS if k in body},
        )
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, 400)
    return await asyncio.to_thread(
        _tax_estimate_answer,
        request, user["username"], user_ctx, ledger,
        quarter=body.get("quarter"), year=body.get("year"),
    )


# =============================================================================
# Config CRUD routes (DB-backed money config — invoicing / tax / monarch)
# =============================================================================


def _tax_fields(obj, defaults: dict) -> dict:
    return {name: getattr(obj, name) for name in defaults}


def _client_to_dict(c) -> dict:
    from istota.money.core import vat

    return {
        "key": c.key, "name": c.name, "address": c.address, "email": c.email,
        "terms": c.terms, "ar_account": c.ar_account, "entity": c.entity,
        "schedule": c.schedule, "schedule_day": c.schedule_day,
        "reminder_days": c.reminder_days, "notifications": c.notifications,
        "days_until_overdue": c.days_until_overdue,
        "ledger_posting": c.ledger_posting,
        "bundles": c.bundles, "separate": c.separate,
        **_tax_fields(c, vat.CLIENT_TAX_FIELDS),
    }


def _company_to_dict(c) -> dict:
    from istota.money.core import vat

    return {
        "key": c.key, "name": c.name, "address": c.address, "email": c.email,
        "payment_instructions": c.payment_instructions, "logo": c.logo,
        "ar_account": c.ar_account, "bank_account": c.bank_account,
        "currency": c.currency,
        "payment_detection_enabled": c.payment_detection_enabled,
        "payment_detection_ledger": c.payment_detection_ledger,
        "payment_detection_income_account": c.payment_detection_income_account,
        **_tax_fields(c, vat.ENTITY_TAX_FIELDS),
    }


def _service_to_dict(s) -> dict:
    from istota.money.core import vat

    return {
        "key": s.key, "display_name": s.display_name, "rate": s.rate,
        "type": s.type, "income_account": s.income_account,
        **_tax_fields(s, vat.SERVICE_TAX_FIELDS),
    }


# --- Collection write plumbing ------------------------------------------------
#
# The `/config/*` collection routes started as a thin passthrough for a trusted
# CLI caller. What follows makes them safe for a browser form: real create
# semantics, shape-checked bodies, and delete guards. The *value* invariants
# (closed sets, ranges, account shapes) live in `config_store` so the CLI and
# the agent get them too; these helpers only cover JSON shape, and map the
# store's `ValueError` onto a 400.

# Which fields each collection accepts, split by JSON type so the coercers can
# check them uniformly. Mirrors `config_store`'s allowed sets.
_CLIENT_TEXT_FIELDS = (
    "name", "address", "email", "ar_account", "entity", "schedule", "notifications",
    "country", "tax_id", "vat_id", "currency", "vat_treatment", "invoice_language",
)
_CLIENT_INT_FIELDS = ("schedule_day", "reminder_days", "days_until_overdue")
_ENTITY_TEXT_FIELDS = (
    "name", "address", "email", "payment_instructions", "logo",
    "ar_account", "bank_account", "currency",
    "payment_detection_ledger", "payment_detection_income_account",
    "jurisdiction", "tax_id", "vat_id", "vat_status", "exemption_basis",
    "number_pattern", "bank_iban", "bank_swift", "business_start", "vat_account",
)
_SERVICE_TEXT_FIELDS = (
    "display_name", "type", "income_account", "vat_rate", "unit", "pkwiu", "ryczalt_rate",
)


def _coerce_text_fields(body: dict, names: tuple[str, ...]) -> tuple[dict, str | None]:
    fields: dict = {}
    for key in names:
        if key not in body:
            continue
        value = body[key]
        if not isinstance(value, str):
            return {}, f"invalid {key} — expected text"
        # _CONTROL_CHARS_RE deliberately excludes \x0a, so a multi-line address
        # or payment-instructions block passes and a stray \r doesn't.
        if _CONTROL_CHARS_RE.search(value):
            return {}, f"invalid {key} — control characters are not allowed"
        fields[key] = value
    return fields, None


def _coerce_int_fields(body: dict, names: tuple[str, ...]) -> tuple[dict, str | None]:
    fields: dict = {}
    for key in names:
        if key not in body:
            continue
        value = body[key]
        # JSON `true` is an int to Python; without this it lands as day 1.
        if isinstance(value, bool) or not isinstance(value, int):
            return {}, f"invalid {key} — expected a whole number"
        fields[key] = value
    return fields, None


def _coerce_client_fields(body: dict) -> tuple[dict, str | None]:
    """Pull the writable subset out of a client body, or return an error.

    Modelled on `_coerce_work_fields`. Two rules the forms depend on: send
    `""` (never `null`) to clear an optional field, since the store skips
    `None` and would silently keep the old value; and omit `bundles` /
    `separate` entirely to preserve what's stored.
    """
    allowed = (
        set(_CLIENT_TEXT_FIELDS) | set(_CLIENT_INT_FIELDS)
        | {"terms", "ledger_posting", "is_business", "bundles", "separate"}
    )
    unknown = set(body) - allowed
    if unknown:
        return {}, f"unknown keys: {sorted(unknown)}"

    fields, err = _coerce_text_fields(body, _CLIENT_TEXT_FIELDS)
    if err:
        return {}, err
    ints, err = _coerce_int_fields(body, _CLIENT_INT_FIELDS)
    if err:
        return {}, err
    fields.update(ints)

    if "terms" in body:
        terms = body["terms"]
        # The model is `int | str`: 30 and "NET 15" are both meaningful.
        if isinstance(terms, bool) or not isinstance(terms, (int, str)):
            return {}, "invalid terms — expected a number of days or a label"
        if isinstance(terms, str) and _CONTROL_CHARS_RE.search(terms):
            return {}, "invalid terms — control characters are not allowed"
        fields["terms"] = terms

    for name in ("ledger_posting", "is_business"):
        if name in body:
            if not isinstance(body[name], bool):
                return {}, f"invalid {name} — expected true or false"
            fields[name] = body[name]

    if "separate" in body:
        value = body["separate"]
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            return {}, "invalid separate — expected a list of service keys"
        fields["separate"] = value

    if "bundles" in body:
        value = body["bundles"]
        if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
            return {}, "invalid bundles — expected a list of objects"
        fields["bundles"] = value

    return fields, None


def _coerce_entity_fields(body: dict) -> tuple[dict, str | None]:
    unknown = set(body) - (set(_ENTITY_TEXT_FIELDS) | {"payment_detection_enabled"})
    if unknown:
        return {}, f"unknown keys: {sorted(unknown)}"
    fields, err = _coerce_text_fields(body, _ENTITY_TEXT_FIELDS)
    if err:
        return {}, err
    if "payment_detection_enabled" in body:
        enabled = body["payment_detection_enabled"]
        if not isinstance(enabled, bool):
            return {}, "invalid payment_detection_enabled — expected a boolean"
        fields["payment_detection_enabled"] = enabled
    return fields, None


def _validate_entity_detection(user_ctx: UserContext, key: str, fields: dict) -> bool:
    """Validate the detection pair; True when the save turns detection on."""
    from dataclasses import replace
    from istota.money import config_store
    from istota.money.core.models import CompanyConfig
    from istota.money.invoice_review import turns_detection_on, validate_payment_detection

    previous = config_store.load_invoicing(user_ctx.db_path).companies.get(key)
    company = replace(previous or CompanyConfig(name="", key=key), **fields)
    fields["payment_detection_ledger"] = validate_payment_detection(
        company, user_ctx.ledgers, previous=previous,
    )
    return turns_detection_on(
        replace(company, payment_detection_ledger=fields["payment_detection_ledger"]), previous,
    )


def _publish_exempt_limit(request: Request, user: dict, config, summaries: list[dict]) -> None:
    """The VAT exemption bell for the newest status the issued invoices carried.

    Written here and handed to the daemon for delivery (``web=True``)."""
    from istota.notifications.resolvers import money_vat_limit

    latest = {}
    for summary in summaries:
        status = summary.get("exempt_limit")
        if status:
            latest[(status["entity"], status["year"])] = status
    if not latest:
        return
    istota_config = getattr(request.app.state, "istota_config", None)
    money_vat_limit.publish(
        istota_config, getattr(istota_config, "db_path", None), user["username"],
        list(latest.values()),
        entity_names={key: company.name for key, company in config.companies.items()},
        web=True,
    )


def _match_after_change(request: Request, user: dict, user_ctx: UserContext) -> dict:
    """Match the ledger's credits after an invoice is issued or detection is
    switched on (ISSUE-1285). Writes bell rows and sends nothing: the web
    process is not a delivery producer."""
    from istota.money.invoice_review import match_open_invoices, notice_publisher

    try:
        config = _load_invoicing_config(user_ctx)
    except Exception:  # noqa: BLE001
        return {}
    if config is None or not user_ctx.data_dir or user_ctx.db_path is None:
        return {}
    istota_config = getattr(request.app.state, "istota_config", None)
    return match_open_invoices(
        config, user_ctx.data_dir, user_ctx.db_path, user_ctx.ledgers,
        publish=notice_publisher(istota_config, getattr(istota_config, "db_path", None),
                                 user["username"]),
    )


def _coerce_service_fields(body: dict) -> tuple[dict, str | None]:
    unknown = set(body) - (set(_SERVICE_TEXT_FIELDS) | {"rate"})
    if unknown:
        return {}, f"unknown keys: {sorted(unknown)}"

    fields, err = _coerce_text_fields(body, _SERVICE_TEXT_FIELDS)
    if err:
        return {}, err

    if "rate" in body:
        rate = body["rate"]
        if isinstance(rate, bool):
            return {}, "invalid rate — expected a number"
        if not isinstance(rate, (int, float, str)):
            return {}, "invalid rate — expected a number"
        # The finite / non-negative rule is the store's; it raises and the
        # route maps it, so a rule stated once surfaces on both surfaces.
        fields["rate"] = rate

    return fields, None


_BODY_INVALID = object()


async def _read_body(request: Request):
    """Parse a JSON object body, or return `_BODY_INVALID`.

    An absent body is `{}` (a no-op update, which the upserts handle). A body
    that is present but unparseable, or parses to something other than an
    object, has to be an error: reading it as `{}` turned a broken request into
    a silent write that created a defaults-only record and answered 200.
    """
    raw = await request.body()
    if not raw.strip():
        return {}
    try:
        body = json.loads(raw)
    except ValueError:
        return _BODY_INVALID
    return body if isinstance(body, dict) else _BODY_INVALID


def _error(message: str, status: int, **extra) -> JSONResponse:
    return JSONResponse(
        {"status": "error", "error": message, **extra}, status_code=status,
    )


def _bad_body() -> JSONResponse:
    return _error("invalid body — expected a JSON object", 400)


def _requires_existing(request: Request) -> bool:
    """Whether this PUT should 404 rather than create (`?create=false`)."""
    return request.query_params.get("create", "").lower() in ("false", "0", "no")


def _scan_refusal(scan, kind: str, key: str) -> JSONResponse | None:
    """Map a blocking `ReferenceScan` onto the response to send instead."""
    if scan.scan_failed is not None:
        return _error(
            f"could not check what references this {kind}: {scan.scan_failed}", 500,
        )
    if scan.blocked_reason is not None:
        return _error(scan.blocked_reason, 409, references=scan.references)
    return None


@router.get("/config/invoicing")
async def api_config_invoicing(user_ctx: UserContext = Depends(get_user_config)):
    from istota.money import config_store
    cfg = config_store.load_invoicing(user_ctx.db_path)
    return {
        "status": "ok",
        "settings": {
            "accounting_path": cfg.accounting_path,
            "invoice_output": cfg.invoice_output,
            "next_invoice_number": cfg.next_invoice_number,
            "default_entity": cfg.default_entity,
            "currency": cfg.currency,
            "default_ar_account": cfg.default_ar_account,
            "default_bank_account": cfg.default_bank_account,
            "notifications": cfg.notifications,
            "days_until_overdue": cfg.days_until_overdue,
        },
    }


@router.put("/config/invoicing")
async def api_config_invoicing_put(
    request: Request, user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Update scalar invoicing settings.

    Body: a JSON object with any of the scalar setting keys. Unknown keys are
    rejected. Collection edits go through the per-entity routes below.

    Shape-checked like the collection routes rather than `setattr`-ing whatever
    arrives: a string `next_invoice_number` sails into `max(...)` in the
    generator and raises there, and a `default_entity` naming no company is
    what leaves `load_invoicing` falling back to an arbitrary one — the state
    the entity delete guard has to reason about.
    """
    from istota.money import config_store
    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    cfg = config_store.load_invoicing(user_ctx.db_path)
    text_keys = (
        "accounting_path", "invoice_output", "default_entity",
        "default_ar_account", "default_bank_account", "notifications",
    )
    int_keys = ("next_invoice_number", "days_until_overdue")
    bad = set(body) - (set(text_keys) | set(int_keys) | {"currency"})
    if bad:
        return _error(f"unknown keys: {sorted(bad)}", 400)

    fields, err = _coerce_text_fields(body, text_keys)
    if err:
        return _error(err, 400)
    ints, err = _coerce_int_fields(body, int_keys)
    if err:
        return _error(err, 400)
    fields.update(ints)
    if "currency" in body:
        if not isinstance(body["currency"], str):
            return _error("invalid currency — expected text", 400)
        fields["currency"] = body["currency"]

    if fields.get("next_invoice_number") is not None and fields["next_invoice_number"] < 1:
        return _error("invalid next_invoice_number — expected at least 1", 400)
    if fields.get("days_until_overdue") is not None and fields["days_until_overdue"] < 0:
        return _error("invalid days_until_overdue — expected at least 0", 400)
    if fields.get("default_entity") and fields["default_entity"] not in cfg.companies:
        return _error(
            f"unknown entity '{fields['default_entity']}' — create it first", 400,
        )
    try:
        config_store.check_invoicing_scalars(fields)
    except ValueError as exc:
        return _error(str(exc), 400)

    for k, v in fields.items():
        setattr(cfg, k, v)
    config_store.save_invoicing(user_ctx.db_path, cfg, replace_collections=False)
    return {"status": "ok"}


@router.get("/config/companies")
async def api_config_companies(user_ctx: UserContext = Depends(get_user_config)):
    from istota.money import config_store
    cfg = config_store.load_invoicing(user_ctx.db_path)
    return {
        "status": "ok",
        "companies": [_company_to_dict(c) for c in cfg.companies.values()],
    }


@router.post("/config/companies")
async def api_config_companies_post(
    request: Request, user_ctx: UserContext = Depends(get_user_config),
    user: dict = Depends(require_auth),
    _csrf: None = Depends(verify_origin),
):
    """Create an entity. 409 when the key is taken — create means create."""
    from istota.money import config_store
    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    key = body.get("key")
    if not key or not isinstance(key, str):
        return _error("key required", 400)
    fields, err = _coerce_entity_fields({k: v for k, v in body.items() if k != "key"})
    if err:
        return _error(err, 400)
    try:
        starts_detection = _validate_entity_detection(user_ctx, key, fields)
        comp, state = config_store.upsert_company(
            user_ctx.db_path, key, create_only=True, **fields,
        )
    except config_store.KeyExistsError as exc:
        return _error(str(exc), 409)
    except ValueError as exc:
        return _error(str(exc), 400)
    out = {"status": "ok", "state": state, "company": _company_to_dict(comp)}
    matching = _match_after_change(request, user, user_ctx) if starts_detection else {}
    if matching:
        out["invoice_matching"] = matching
    return out


@router.put("/config/companies/{key}")
async def api_config_companies_put(
    key: str, request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    user: dict = Depends(require_auth),
    _csrf: None = Depends(verify_origin),
):
    """Update an entity.

    Upsert by default, for `ensure`-style callers. `?create=false` makes it
    strict, which is what the browser forms send: they only ever PUT a record
    they believe exists, so a key another tab deleted meanwhile should 404
    rather than being resurrected as a partial record built from the form's
    fields and defaults for everything else.
    """
    from istota.money import config_store
    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    fields, err = _coerce_entity_fields(body)
    if err:
        return _error(err, 400)
    if _requires_existing(request) and key not in config_store.load_invoicing(
        user_ctx.db_path,
    ).companies:
        return _error(f"entity '{key}' not found", 404)
    try:
        starts_detection = _validate_entity_detection(user_ctx, key, fields)
        comp, state = config_store.upsert_company(user_ctx.db_path, key, **fields)
    except ValueError as exc:
        return _error(str(exc), 400)
    out = {"status": "ok", "state": state, "company": _company_to_dict(comp)}
    matching = _match_after_change(request, user, user_ctx) if starts_detection else {}
    if matching:
        out["invoice_matching"] = matching
    return out


@router.delete("/config/companies/{key}")
async def api_config_companies_delete(
    key: str, user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Delete an entity, refusing while anything still points at it.

    Strict because the failure lands on a generated PDF: a client whose entity
    vanished falls back to whichever company `load_invoicing` picked, so the
    next invoice carries a different legal entity's name, address and payment
    instructions, with nothing on it saying so.
    """
    from istota.money import config_refs, config_store

    if key not in config_store.load_invoicing(user_ctx.db_path).companies:
        return _error(f"entity '{key}' not found", 404)

    scan = config_refs.entity_references(user_ctx.db_path, user_ctx.data_dir, key)
    refusal = _scan_refusal(scan, "entity", key)
    if refusal:
        return refusal

    removed = config_store.delete_company(user_ctx.db_path, key)
    return {"status": "ok", "removed": removed, "references": scan.references}


@router.get("/config/clients")
async def api_config_clients(user_ctx: UserContext = Depends(get_user_config)):
    from istota.money import config_store
    cfg = config_store.load_invoicing(user_ctx.db_path)
    return {
        "status": "ok",
        "clients": [_client_to_dict(c) for c in cfg.clients.values()],
    }


@router.post("/config/clients")
async def api_config_clients_post(
    request: Request, user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Create a client. 409 when the key is taken — create means create."""
    from istota.money import config_store
    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    key = body.get("key")
    if not key or not isinstance(key, str):
        return _error("key required", 400)
    fields, err = _coerce_client_fields({k: v for k, v in body.items() if k != "key"})
    if err:
        return _error(err, 400)
    try:
        client, state = config_store.upsert_client(
            user_ctx.db_path, key, create_only=True, **fields,
        )
    except config_store.KeyExistsError as exc:
        return _error(str(exc), 409)
    except ValueError as exc:
        return _error(str(exc), 400)
    return {"status": "ok", "state": state, "client": _client_to_dict(client)}


@router.put("/config/clients/{key}")
async def api_config_clients_put(
    key: str, request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Update a client. Upsert by default; `?create=false` 404s a missing key."""
    from istota.money import config_store
    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    fields, err = _coerce_client_fields(body)
    if err:
        return _error(err, 400)
    if _requires_existing(request) and key not in config_store.load_invoicing(
        user_ctx.db_path,
    ).clients:
        return _error(f"client '{key}' not found", 404)
    try:
        client, state = config_store.upsert_client(user_ctx.db_path, key, **fields)
    except ValueError as exc:
        return _error(str(exc), 400)
    return {"status": "ok", "state": state, "client": _client_to_dict(client)}


@router.delete("/config/clients/{key}")
async def api_config_clients_delete(
    key: str, user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Delete a client.

    The soft case of the three: invoice grouping is by the entry's client key,
    so entries and invoices survive and only the display name degrades to the
    raw key (which the work list already flags as `unknown_client`). The
    reference count comes back so the UI can say what it cost.

    Because the delete destroys nothing, an unreadable work store degrades to
    an unknown count rather than refusing — the two strict guards refuse there,
    but doing so here would strand a user behind a stray `\\r` in a year file.
    """
    from istota.money import config_refs, config_store

    if key not in config_store.load_invoicing(user_ctx.db_path).clients:
        return _error(f"client '{key}' not found", 404)

    scan = config_refs.client_references(user_ctx.db_path, user_ctx.data_dir, key)
    removed = config_store.delete_client(user_ctx.db_path, key)
    return {"status": "ok", "removed": removed, "references": scan.references}


@router.get("/config/services")
async def api_config_services(user_ctx: UserContext = Depends(get_user_config)):
    from istota.money import config_store
    cfg = config_store.load_invoicing(user_ctx.db_path)
    return {
        "status": "ok",
        "services": [_service_to_dict(s) for s in cfg.services.values()],
    }


@router.post("/config/services")
async def api_config_services_post(
    request: Request, user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Create a service. 409 when the key is taken — create means create."""
    from istota.money import config_store
    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    key = body.get("key")
    if not key or not isinstance(key, str):
        return _error("key required", 400)
    fields, err = _coerce_service_fields({k: v for k, v in body.items() if k != "key"})
    if err:
        return _error(err, 400)
    try:
        svc, state = config_store.upsert_service(
            user_ctx.db_path, key, create_only=True, **fields,
        )
    except config_store.KeyExistsError as exc:
        return _error(str(exc), 409)
    except ValueError as exc:
        return _error(str(exc), 400)
    return {"status": "ok", "state": state, "service": _service_to_dict(svc)}


@router.put("/config/services/{key}")
async def api_config_services_put(
    key: str, request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Update a service. Upsert by default; `?create=false` 404s a missing key."""
    from istota.money import config_store
    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    fields, err = _coerce_service_fields(body)
    if err:
        return _error(err, 400)
    if _requires_existing(request) and key not in config_store.load_invoicing(
        user_ctx.db_path,
    ).services:
        return _error(f"service '{key}' not found", 404)
    try:
        svc, state = config_store.upsert_service(user_ctx.db_path, key, **fields)
    except ValueError as exc:
        return _error(str(exc), 400)
    return {"status": "ok", "state": state, "service": _service_to_dict(svc)}


@router.delete("/config/services/{key}")
async def api_config_services_delete(
    key: str, user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Delete a service, refusing while any work entry names it.

    The strictest of the three guards, because deletion breaks time in both
    directions: `build_line_items` skips an entry whose service is missing, so
    future work goes unbilled, *and* the invoice list rebuilds its totals from
    live config, so every past invoice containing such an entry re-renders
    short. To retire a service, reassign or remove the entries first.
    """
    from istota.money import config_refs, config_store

    if key not in config_store.load_invoicing(user_ctx.db_path).services:
        return _error(f"service '{key}' not found", 404)

    scan = config_refs.service_references(user_ctx.db_path, user_ctx.data_dir, key)
    refusal = _scan_refusal(scan, "service", key)
    if refusal:
        return refusal

    removed = config_store.delete_service(user_ctx.db_path, key)
    return {"status": "ok", "removed": removed, "references": scan.references}


@router.get("/config/tax")
async def api_config_tax(user_ctx: UserContext = Depends(get_user_config)):
    from istota.money import config_store
    cfg = config_store.load_tax(user_ctx.db_path)
    return {
        "status": "ok",
        "tax": {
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
        },
    }


@router.put("/config/tax")
async def api_config_tax_put(
    request: Request, user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    from istota.money import config_store
    body = await request.json()
    try:
        config_store.validate_tax_amounts(body)
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, 400)
    cfg = config_store.load_tax(user_ctx.db_path)
    allowed = {
        "filing_status", "tax_year", "state",
        "you", "spouse",
        "federal_estimated_paid", "state_estimated_paid",
        "enable_qbi_deduction",
        "prior_year_federal_tax", "prior_year_state_tax", "prior_year_agi",
        "prior_year_state_agi",
    }
    bad = set(body) - allowed
    if bad:
        return JSONResponse(
            {"status": "error", "error": f"unknown keys: {sorted(bad)}"}, 400,
        )
    try:
        state = config_store.validate_tax_scalars(
            **{k: body[k] for k in ("filing_status", "tax_year", "state") if k in body},
        )
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, 400)
    if state is not config_store.UNSET:
        body = {**body, "state": state}
    for k, v in body.items():
        if k in config_store.EARNERS:
            earner = getattr(cfg, k)
            for field, value in v.items():
                setattr(earner, field, value)
        else:
            setattr(cfg, k, v)
    config_store.save_tax(user_ctx.db_path, cfg, replace_collections=False)
    return {"status": "ok"}


@router.get("/config/tax/jurisdictions")
async def api_config_tax_jurisdictions(
    user_ctx: UserContext = Depends(get_user_config),
):
    """The selectable states, whether each taxes income, and what we ship.

    ``has_bundled_data`` drives the "you will need to enter brackets" hint on
    the settings page, so a user is told before they pick rather than after.
    The filing statuses and their labels, and the federal safe-harbor AGI
    threshold per status, come from here so the page holds no copy of either.
    """
    from istota.money.core.tax import SAFE_HARBOR_AGI_THRESHOLD

    rates = load_tax_rates()
    bundled = set(rates.bundled_state_codes())
    return {
        "status": "ok",
        "jurisdictions": [
            {
                "code": j.code,
                "name": j.name,
                "taxes_income": j.taxes_income,
                "has_bundled_data": j.code in bundled,
                "note": j.note,
            }
            for j in rates.jurisdictions
        ],
        "filing_statuses": [
            {"value": s, "label": FILING_STATUS_LABELS[s]} for s in FILING_STATUSES
        ],
        "safe_harbor_agi_threshold": {
            s: SAFE_HARBOR_AGI_THRESHOLD[s] for s in FILING_STATUSES
        },
    }


def _resolved_field(value, *, overridden: bool) -> dict:
    """One rate field plus whether it is the user's number or the shipped one."""
    return {"value": value, "overridden": overridden}


@router.get("/config/tax/resolved")
async def api_config_tax_resolved(
    year: int | None = None,
    filing_status: str | None = None,
    state: str | None = None,
    user_ctx: UserContext = Depends(get_user_config),
):
    """The rates actually in use, per field, with provenance.

    All three selectors default to the configured values but are overridable,
    because the settings page previews an edit before it is saved — a year the
    user is not currently filing for, or a state they have just picked from the
    dropdown. Without the override the form shows the previous state's brackets
    beside the new state's name, which reads as a bug.
    """
    from istota.money import config_store

    cfg = config_store.load_tax(user_ctx.db_path)
    tax_year = year or cfg.tax_year
    status = filing_status or cfg.filing_status
    if status not in FILING_STATUSES:
        return JSONResponse(
            {"status": "error", "error": f"unknown filing status: {status}"}, 400,
        )

    rates = load_tax_rates()
    fed_rates = rates.federal_year(tax_year)
    fed_override = config_store.get_tax_schedule(
        user_ctx.db_path, tax_year, config_store.FEDERAL_JURISDICTION, status,
    ) or {}

    def _pick(override_key: str, bundled):
        got = fed_override.get(override_key)
        return _resolved_field(
            got if got is not None else bundled, overridden=got is not None,
        )

    federal = {
        "standard_deduction": _pick(
            "standard_deduction",
            fed_rates.standard_deduction(status) if fed_rates else None,
        ),
        "brackets": _pick(
            "brackets",
            [list(b) for b in fed_rates.brackets(status)] if fed_rates else [],
        ),
        "provenance": _provenance_dict(fed_rates),
    }

    # Payroll scalars are year-keyed and status-agnostic, so they come from the
    # legacy year table rather than a schedule row.
    year_rows = {
        r["tax_year"]: r
        for r in config_store.list_tax_year_rates(user_ctx.db_path)
    }
    payroll_override = year_rows.get(tax_year) or {}
    bundled_payroll = fed_rates.payroll if fed_rates else None
    payroll = {}
    for key, bundled_value in (
        ("ss_wage_base", bundled_payroll.ss_wage_base if bundled_payroll else None),
        ("ss_rate", bundled_payroll.ss_rate if bundled_payroll else None),
        ("medicare_rate", bundled_payroll.medicare_rate if bundled_payroll else None),
        ("se_taxable_fraction",
         bundled_payroll.se_taxable_fraction if bundled_payroll else None),
    ):
        got = payroll_override.get(key)
        payroll[key] = _resolved_field(
            got if got is not None else bundled_value, overridden=got is not None,
        )

    # `state` of "" is a real selection (no state tax) and must not fall back
    # to the configured one, so this keys on None rather than falsiness.
    state_code = cfg.state if state is None else state.strip().upper()
    state_block = None
    if state_code:
        state_block = _resolved_state_block(
            user_ctx.db_path, rates, state_code, tax_year, status,
        )

    return {
        "status": "ok",
        "tax_year": tax_year,
        "filing_status": status,
        "federal": federal,
        "payroll": payroll,
        "state": state_block,
    }


def _provenance_dict(rates) -> dict:
    """The citation block for a resolved rate set.

    `overridden` is False here because this endpoint reports it per *field*
    alongside each value, not once for the whole block.
    """
    from istota.money.core.tax import build_provenance
    return build_provenance(rates, overridden=False)


def _resolved_state_block(db_path, rates, code: str, tax_year: int, status: str) -> dict:
    """The state half of the resolved-rates payload.

    Carries ``available`` plus a reason for the same purpose the estimate does:
    "no brackets yet" and "this state levies none" want different UI, and
    neither is a zero.
    """
    from istota.money import config_store

    jurisdiction = rates.jurisdiction(code)
    if jurisdiction is None:
        # Resolved before the schedule lookup, which validates the jurisdiction
        # and raises. Without this the endpoint 500s on a state the config
        # already holds — and a stored typo has no UI route back, since this is
        # the settings page's own loader.
        return {
            "code": code,
            "name": "",
            "taxes_income": False,
            "available": False,
            "reason": "unknown_state",
            "starts_from": "federal_agi",
            "installment_schedule": None,
            "standard_deduction": _resolved_field(None, overridden=False),
            "brackets": _resolved_field([], overridden=False),
            "provenance": _provenance_dict(None),
            "safe_harbor": None,
            "safe_harbor_omitted_reason": "",
        }
    bundled = rates.state_year(code, tax_year)
    override = config_store.get_tax_schedule(db_path, tax_year, code, status) or {}

    ov_brackets = override.get("brackets")
    ov_std = override.get("standard_deduction")
    brackets = ov_brackets if ov_brackets is not None else (
        [list(b) for b in bundled.brackets(status)] if bundled else []
    )
    std_ded = ov_std if ov_std is not None else (
        bundled.standard_deduction(status) if bundled else None
    )

    reason = ""
    if not jurisdiction.taxes_income:
        reason = "no_income_tax"
    elif not brackets:
        reason = "no_brackets"

    meta = rates.state_meta(code)
    return {
        "code": code,
        "name": jurisdiction.name,
        "taxes_income": jurisdiction.taxes_income,
        "available": reason == "",
        "reason": reason,
        "starts_from": meta.starts_from if meta else "federal_agi",
        "installment_schedule": list(meta.installment_schedule) if meta else None,
        "standard_deduction": _resolved_field(std_ded, overridden=ov_std is not None),
        "brackets": _resolved_field(brackets, overridden=ov_brackets is not None),
        "provenance": _provenance_dict(bundled),
        "safe_harbor": _safe_harbor_block(rates.state_safe_harbor(code, tax_year), status),
        "safe_harbor_omitted_reason": rates.omitted_safe_harbor().get(code, ""),
    }


def _safe_harbor_block(rule, status: str) -> dict | None:
    """A state's own safe-harbor rule for the settings page, or None when none is bundled.

    Thresholds are given for ``status`` only: the page needs to know which AGI
    field matters and which figure to quote, not the other statuses' figures.
    """
    if rule is None:
        return None
    prior = rule.prior_year
    prior_block = None
    if prior is not None:
        prior_block = {
            "share": prior.share,
            "higher_share": prior.higher_share,
            "higher_when_agi_over": (prior.higher_when_agi_over or {}).get(status),
            "agi_basis": prior.agi_basis,
            "excluded_when_current_agi_at_least": (
                prior.excluded_when_current_agi_at_least or {}
            ).get(status),
        }
    return {
        "current_year_share": rule.current_year_share,
        "prior_year": prior_block,
        "provenance": _provenance_dict(rule),
    }


# Writable on `tax_year_rates` but read by nothing since the schedules table
# took over — see `config_store.migrate_tax_schedules`.
_LEGACY_YEAR_RATE_KEYS = frozenset({
    "federal_brackets", "ca_brackets",
    "federal_standard_deduction", "ca_standard_deduction",
})


def _validate_brackets(raw) -> str | None:
    """Reject a bracket table that would misbehave inside ``apply_brackets``.

    That function indexes ``b[0]``/``b[1]`` and walks the pairs in order, so a
    ragged pair fails mid-estimate and an unsorted table computes a plausible
    but wrong figure. Both are worth refusing at the boundary instead.
    """
    if raw is None:
        return None
    if not isinstance(raw, list) or not raw:
        return "brackets must be a non-empty array of [threshold, rate] pairs"
    last = None
    for pair in raw:
        if (not isinstance(pair, list) or len(pair) != 2
                or any(isinstance(v, bool) or not isinstance(v, (int, float))
                       or not math.isfinite(v)
                       for v in pair)):
            # `isfinite` is not fussiness: Starlette renders with
            # allow_nan=False, so an Infinity that got stored raises on the way
            # back out and 500s both the estimate and the settings page's own
            # loader — leaving no UI route back to the value that broke it.
            return f"malformed bracket: {pair!r} (expected [threshold, rate])"
        threshold, rate = pair
        if threshold < 0:
            return f"bracket threshold must not be negative: {threshold}"
        if not 0 <= rate <= 1:
            return f"bracket rate must be a fraction between 0 and 1: {rate}"
        if last is not None and threshold <= last:
            return "bracket thresholds must ascend and not repeat"
        last = threshold
    return None


@router.get("/config/tax/schedules")
async def api_config_tax_schedules(user_ctx: UserContext = Depends(get_user_config)):
    from istota.money import config_store
    return {
        "status": "ok",
        "schedules": config_store.list_tax_schedules(user_ctx.db_path),
    }


@router.put("/config/tax/schedules/{year}/{jurisdiction}/{filing_status}")
async def api_config_tax_schedules_put(
    year: int, jurisdiction: str, filing_status: str, request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    from istota.money import config_store
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse(
            {"status": "error", "error": "body must be an object"}, 400,
        )
    allowed = {"brackets", "standard_deduction"}
    bad = set(body) - allowed
    if bad:
        return JSONResponse(
            {"status": "error", "error": f"unknown keys: {sorted(bad)}"}, 400,
        )
    if "brackets" in body:
        problem = _validate_brackets(body["brackets"])
        if problem:
            return JSONResponse({"status": "error", "error": problem}, 400)
    std_ded = body.get("standard_deduction", config_store.UNSET)
    if std_ded is not None and not isinstance(std_ded, config_store._Unset):
        if (isinstance(std_ded, bool) or not isinstance(std_ded, (int, float))
                or not math.isfinite(std_ded)):
            return JSONResponse(
                {"status": "error", "error": "standard_deduction must be a finite number"},
                400,
            )
        if std_ded < 0:
            return JSONResponse(
                {"status": "error",
                 "error": "standard_deduction must not be negative"}, 400,
            )
    try:
        state = config_store.upsert_tax_schedule(
            user_ctx.db_path, year, jurisdiction, filing_status,
            brackets=body.get("brackets", config_store.UNSET),
            standard_deduction=std_ded,
        )
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, 400)
    return {"status": "ok", "state": state}


@router.delete("/config/tax/schedules/{year}/{jurisdiction}/{filing_status}")
async def api_config_tax_schedules_delete(
    year: int, jurisdiction: str, filing_status: str,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Drop an override, reverting those fields to the bundled values."""
    from istota.money import config_store
    try:
        removed = config_store.delete_tax_schedule(
            user_ctx.db_path, year, jurisdiction, filing_status,
        )
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, 400)
    return {"status": "ok", "removed": removed}


@router.get("/config/tax/years")
async def api_config_tax_years(user_ctx: UserContext = Depends(get_user_config)):
    from istota.money import config_store
    return {"status": "ok", "years": config_store.list_tax_year_rates(user_ctx.db_path)}


@router.put("/config/tax/years/{year}")
async def api_config_tax_years_put(
    year: int, request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    from istota.money import config_store
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse(
            {"status": "error", "error": "body must be an object"}, 400,
        )
    # The legacy bracket/deduction columns are still writable on the table but
    # nothing reads them any more, so accepting one would return 200 and change
    # nothing at all — a worse answer than a 400 that names where they moved.
    dead = _LEGACY_YEAR_RATE_KEYS & set(body)
    if dead:
        return JSONResponse(
            {"status": "error",
             "error": (f"{sorted(dead)} moved to /config/tax/schedules/"
                       "{year}/{jurisdiction}/{filing_status}, which carries the "
                       "filing-status dimension these lack")}, 400,
        )
    for key, value in body.items():
        # `null` clears the override; anything else must be a usable number.
        # Without this a string lands in a REAL column, comes back a string, and
        # `compute_se_tax` multiplies it — 500ing every later estimate.
        if value is None:
            continue
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < 0):
            return JSONResponse(
                {"status": "error",
                 "error": f"{key} must be a non-negative finite number or null"},
                400,
            )
    try:
        state = config_store.upsert_tax_year_rates(user_ctx.db_path, year, **body)
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, 400)
    return {"status": "ok", "state": state}


@router.delete("/config/tax/years/{year}")
async def api_config_tax_years_delete(
    year: int, user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    from istota.money import config_store
    ok = config_store.delete_tax_year_rates(user_ctx.db_path, year)
    return {"status": "ok", "removed": ok}


@router.get("/config/tax/patterns")
async def api_config_tax_patterns(user_ctx: UserContext = Depends(get_user_config)):
    from istota.money import config_store
    return {
        "status": "ok",
        "patterns": config_store.list_tax_patterns(user_ctx.db_path),
    }


@router.put("/config/tax/patterns")
async def api_config_tax_patterns_put(
    request: Request, user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Replace-all per-kind. Body: ``{"se_income": [...], "se_expense": [...]}``."""
    from istota.money import config_store
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse(
            {"status": "error", "error": "body must be an object"}, 400,
        )
    try:
        config_store.replace_tax_patterns(
            user_ctx.db_path,
            {k: v for k, v in body.items() if k in ("se_income", "se_expense")},
        )
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, 400)
    return {"status": "ok"}


@router.get("/config/tax/accounts")
async def api_config_tax_accounts(
    request: Request,
    year: int | None = Query(None, ge=1900, le=2200),
    user: dict = Depends(require_auth),
    user_ctx: UserContext = Depends(get_user_config),
):
    """The tax ledger's Income and Expenses accounts as the SE patterns count them.

    ``ledger`` is null, with ``reason``, when there is no tax ledger to read.
    """
    from istota.money.core.tax import se_accounts_view

    tax_name, tax_path, reason = _tax_ledger(user_ctx)
    if tax_path is None:
        return {"status": "ok", "ledger": tax_name if reason == "tax_ledger_missing" else None,
                "reason": reason}
    config = _load_tax_config(user_ctx)
    if config is None:
        from istota.money.core.models import TaxConfig

        # No patterns stored counts nothing; TaxConfig's own defaults are not stored ones.
        config = TaxConfig(se_income_accounts=[], se_expense_accounts=[])
    # The configured tax year, as the CLI and the skill default to.
    view_year = year or config.tax_year
    try:
        view = await asyncio.to_thread(se_accounts_view, tax_path, config, view_year)
    except Exception as exc:
        logger.warning("money_tax_accounts_unread error=%s", type(exc).__name__)
        return _error(f"the {tax_name} ledger could not be read", 502)
    return {"status": "ok", "ledger": tax_name, "reason": None, **view}


@router.get("/config/monarch")
async def api_config_monarch(user_ctx: UserContext = Depends(get_user_config)):
    from istota.money import config_store
    cfg = config_store.load_monarch(user_ctx.db_path)
    return {
        "status": "ok",
        "sync": {
            "lookback_days": cfg.sync.lookback_days,
            "default_account": cfg.sync.default_account,
            "recategorize_account": cfg.sync.recategorize_account,
        },
    }


@router.put("/config/monarch")
async def api_config_monarch_put(
    request: Request, user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    from istota.money import config_store
    body = await request.json()
    allowed = {"lookback_days", "default_account", "recategorize_account"}
    bad = set(body) - allowed
    if bad:
        return JSONResponse(
            {"status": "error", "error": f"unknown keys: {sorted(bad)}"}, 400,
        )
    try:
        config_store.set_monarch_sync(user_ctx.db_path, **body)
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, 400)
    return {"status": "ok"}


@router.get("/config/monarch/intake")
async def api_config_monarch_intake(
    request: Request,
    user: dict = Depends(require_auth),
    user_ctx: UserContext = Depends(get_user_config),
):
    """Which path Monarch syncs take, whether a Monarch session is stored, the
    category conversion's state, and how far the backfill has come."""
    from istota.credentials.store import secret_exists
    from istota.money import config_store, monarch_intake

    framework = _framework_config(request)

    def state() -> dict:
        db_path = getattr(framework, "db_path", None)
        connected = bool(db_path) and secret_exists(
            db_path, user["username"], "monarch", "session_id",
        )
        return {
            "intake_mode": config_store.monarch_intake_mode(user_ctx.db_path),
            "connected": connected,
            "conversion": config_store.monarch_conversion_state(user_ctx.db_path),
            "backfill_through": config_store.get_meta(
                user_ctx.db_path, monarch_intake.BACKFILL_THROUGH,
            ),
        }

    return {"status": "ok", **await asyncio.to_thread(state)}


@router.post("/config/monarch/switch")
async def api_config_monarch_switch(
    request: Request,
    user: dict = Depends(require_auth),
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """`{cutover?, dry_run?, household?}`: the switch to the store, or its plan.

    One way: nothing here writes `intake_mode` back. 409 with `problems` for
    a failed check, 409 while an import runs, 400 with `field` for a bad
    value, 502 when Monarch did not answer. An apply whose booking pass did
    not complete answers `status: partial`: the switch stands, and the next
    store sync finishes the pass.
    """
    from types import SimpleNamespace

    from istota.money import config_store, intake_ops, monarch_intake
    from istota.money._loader import load_user_secrets

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    unknown = sorted(set(body) - {"cutover", "dry_run", "household"})
    if unknown:
        return _error(f"unknown keys: {unknown}", 400)
    dry_run = body.get("dry_run", False)
    if not isinstance(dry_run, bool):
        return _error("dry_run must be a boolean", 400, field="dry_run")
    household = body.get("household")
    if household is not None and not isinstance(household, str):
        return _error("household is a ledger's name", 400, field="household")
    framework = _framework_config(request)
    # The page defaults the cutover to the browser's date, so "today" is the user's.
    today = _resolve_today(request, user["username"])

    def run() -> dict:
        try:
            secrets = load_user_secrets(user["username"], framework) or None
        except Exception:  # noqa: BLE001 - the fetch then says what is missing
            secrets = None
        ctx = SimpleNamespace(
            db_path=user_ctx.db_path, ledgers=list(user_ctx.ledgers), secrets=secrets,
            framework_config=framework, active_user=user["username"],
        )
        return monarch_intake.switch_to_store(
            ctx, cutover=body.get("cutover"), dry_run=dry_run, household=household,
            today=today,
        )

    try:
        result = await asyncio.to_thread(run)
    except config_store.SwitchRefused as exc:
        return _error(str(exc), 409, problems=exc.problems)
    except intake_ops.ImportBusy as exc:
        return _error(str(exc), 409)
    except monarch_intake.MonarchFetchFailed as exc:
        return _error(str(exc), 502)
    except config_store.RulesNotMigratedError as exc:
        return _error(str(exc), 409)
    except ValueError as exc:
        return _validation_error(exc)
    return {"status": result.get("status", "ok"), "result": result}


@router.get("/config/monarch/profiles")
async def api_config_monarch_profiles(
    user_ctx: UserContext = Depends(get_user_config),
):
    """Each profile with `recategorized`, the synced rows it has recategorized."""
    from istota.money import config_store
    from istota.money import db as money_db

    profiles = config_store.list_monarch_profiles(user_ctx.db_path)
    # As the coverage route: `get_db` alone would create an empty file.
    money_db.init_db(user_ctx.db_path)
    with money_db.get_db(user_ctx.db_path) as conn:
        counts = money_db.count_recategorized_by_profile(conn)
    for profile in profiles:
        profile["recategorized"] = counts.get(profile["name"], 0)
    return {"status": "ok", "profiles": profiles}


@router.post("/config/monarch/profiles")
async def api_config_monarch_profiles_post(
    request: Request, user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Create a profile. 409 when the name is taken: create means create."""
    from istota.money import config_store
    body = await request.json()
    name = body.get("name")
    if not name or not isinstance(name, str):
        return _error("name required", 400, field="name")
    try:
        config_store.check_monarch_profile_name(name)
    except ValueError as exc:
        return _error(str(exc), 400, field="name")
    fields = {k: v for k, v in body.items() if k != "name"}
    try:
        prof, state = config_store.upsert_monarch_profile(
            user_ctx.db_path, name, create_only=True, **fields,
        )
    except config_store.KeyExistsError as exc:
        return _error(str(exc), 409, field="name")
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, 400)
    return {"status": "ok", "state": state, "profile": prof}


@router.put("/config/monarch/profiles/{name}")
async def api_config_monarch_profiles_put(
    name: str, request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    from istota.money import config_store
    body = await request.json()
    try:
        prof, state = config_store.upsert_monarch_profile(
            user_ctx.db_path, name, **body,
        )
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, 400)
    return {"status": "ok", "state": state, "profile": prof}


@router.delete("/config/monarch/profiles/{name}")
async def api_config_monarch_profiles_delete(
    name: str, user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    from istota.money import config_store
    ok = config_store.delete_monarch_profile(user_ctx.db_path, name)
    return {"status": "ok", "removed": ok}


def _resolve_profile_query(profile: str | None):
    if profile is None or profile == "" or profile == "global":
        return None
    return profile


@router.get("/config/monarch/account-map")
async def api_config_monarch_account_map(
    profile: str | None = None,
    user_ctx: UserContext = Depends(get_user_config),
):
    from istota.money import config_store
    p = _resolve_profile_query(profile)
    try:
        mapping = config_store.get_account_map(user_ctx.db_path, p)
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, 400)
    return {"status": "ok", "mapping": mapping}


@router.put("/config/monarch/account-map")
async def api_config_monarch_account_map_put(
    request: Request,
    profile: str | None = None,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    from istota.money import config_store
    p = _resolve_profile_query(profile)
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse(
            {"status": "error", "error": "body must be an object"}, 400,
        )
    try:
        config_store.replace_account_map(user_ctx.db_path, p, body)
    except config_store.RulesNotMigratedError as exc:
        return _error(str(exc), 409)
    except config_store.AccountMapRetiredError as exc:
        return _error(str(exc), 409)
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, 400)
    return {"status": "ok"}


@router.get("/config/monarch/category-map")
async def api_config_monarch_category_map(
    profile: str | None = None,
    user_ctx: UserContext = Depends(get_user_config),
):
    from istota.money import config_store
    p = _resolve_profile_query(profile)
    try:
        mapping = config_store.get_category_map(user_ctx.db_path, p)
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, 400)
    return {"status": "ok", "mapping": mapping}


@router.put("/config/monarch/category-map")
async def api_config_monarch_category_map_put(
    request: Request,
    profile: str | None = None,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    from istota.money import config_store
    p = _resolve_profile_query(profile)
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse(
            {"status": "error", "error": "body must be an object"}, 400,
        )
    try:
        config_store.replace_category_map(user_ctx.db_path, p, body)
    except config_store.RulesNotMigratedError as exc:
        return _error(str(exc), 409)
    except config_store.CategoryMapConvertedError as exc:
        return _error(str(exc), 409)
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, 400)
    return {"status": "ok"}


@router.get("/config/monarch/tag-filters")
async def api_config_monarch_tag_filters(
    profile: str | None = None,
    user_ctx: UserContext = Depends(get_user_config),
):
    from istota.money import config_store
    p = _resolve_profile_query(profile)
    try:
        return {"status": "ok", "tags": config_store.get_tag_filters(user_ctx.db_path, p)}
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, 400)


@router.put("/config/monarch/tag-filters")
async def api_config_monarch_tag_filters_put(
    request: Request,
    profile: str | None = None,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Body: ``{"include": [...], "exclude": [...]}`` — replaces both lists."""
    from istota.money import config_store
    p = _resolve_profile_query(profile)
    body = await request.json()
    include = body.get("include", []) or []
    exclude = body.get("exclude", []) or []
    try:
        config_store.replace_tag_filters(user_ctx.db_path, p, include, exclude)
    except config_store.RulesNotMigratedError as exc:
        return _error(str(exc), 409)
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, 400)
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Transaction rules
# ---------------------------------------------------------------------------
#
# A thin layer over `config_store`'s rule accessors. Everything that decides
# anything — validation, the duplicate refusal, the scope test, the ordered
# pass — is below this file; what is here is the HTTP shape and the two
# guards that only exist at this boundary: a scope that must be chosen rather
# than defaulted into, and a preview whose inputs come off the wire.
#
# No error message rendered here may carry a condition value or an account.
# They are the user's own financial data, they reach a response body, and
# `config_store._duplicate_rule_error` and `rules.validate_rule_v2` already
# answer with a field path and a constraint for that reason.

_NOT_MIGRATED = "transaction rules are not migrated yet"

# What a caller writes. `origin` is the store's: `user` on a create, kept on
# an update.
_RULE_WRITE_KEYS = frozenset(
    ("name", "source", "priority", "enabled", "note", "hint", "conditions", "actions"),
)

_TEST_KEYS = frozenset((
    "description", "payee", "category", "subcategory", "type", "account", "notes",
    "ledger_account", "ledger", "source", "tags", "amount",
))


def _reject_unknown_rule_keys(body: dict, allowed) -> JSONResponse | None:
    """Refuse a key the store would not take.

    Not only a nicer message: the accessors are called as
    ``f(db_path, **body)``, so a body carrying ``db_path`` raises
    ``TypeError`` from the call itself and 500s before any validation runs.
    """
    unknown = sorted(set(body) - set(allowed))
    if unknown:
        return _error("unknown field(s): " + ", ".join(unknown), 400)
    return None


def _explicit_scope(body: dict):
    """The ledger and source a rule test runs for, which a caller sends.

    ``''`` is "any", so an omitted one would silently answer about a scope the
    caller is not looking at. ``''`` stays legal; it just has to be sent.

    Returns ``(scope, None)`` or ``(None, response)``.
    """
    missing = [key for key in ("ledger", "source") if key not in body]
    if missing:
        return None, _error(
            "send " + " and ".join(missing)
            + " explicitly; '' is the any-scope value",
            400,
        )
    wrong = [key for key in ("ledger", "source") if not isinstance(body[key], str)]
    if wrong:
        return None, _error(" and ".join(wrong) + " must be a string", 400)
    return (body["ledger"], body["source"]), None


@router.get("/config/transaction-rules")
async def api_transaction_rules(
    source: str | None = None,
    q: str | None = None,
    origin: str | None = None,
    include_disabled: bool = True,
    user_ctx: UserContext = Depends(get_user_config),
):
    """Every rule in evaluation order, narrowed by the editor's filters.

    ``?source=`` is exact (``''`` lists the any-source rules); ``q`` searches
    names, condition values and action targets. 409 before the v2 migration.
    """
    from istota.money import config_store

    try:
        rules = config_store.list_transaction_rules(
            user_ctx.db_path, source=source, q=q or None, origin=origin,
            include_disabled=include_disabled,
        )
    except config_store.RulesNotMigratedError:
        return _error(_NOT_MIGRATED, 409)
    return {"status": "ok", "rules": rules}


async def _rule_write_body(request: Request):
    body = await _read_body(request)
    if body is _BODY_INVALID:
        return None, _bad_body()
    bad = _reject_unknown_rule_keys(body, _RULE_WRITE_KEYS)
    if bad is not None:
        return None, bad
    return body, None


@router.post("/config/transaction-rules")
async def api_transaction_rules_create(
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Create one rule. ``source`` is required: the widest scope has to be
    chosen, not defaulted into."""
    from istota.money import config_store

    body, err = await _rule_write_body(request)
    if err is not None:
        return err
    if not isinstance(body.get("source"), str):
        return _error(
            "send source explicitly; '' is the any-source value", 400, field="source",
        )
    try:
        rule = config_store.create_transaction_rule(user_ctx.db_path, **body)
    except config_store.RulesNotMigratedError as exc:
        return _error(str(exc), 409)
    except ValueError as exc:
        return _validation_error(exc)
    return {"status": "ok", "rule": rule}


@router.put("/config/transaction-rules/{rule_id}")
async def api_transaction_rules_update(
    rule_id: int,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Replace one rule. The whole rule, not a patch: conditions and actions
    are lists, and merging two lists has no meaning a user would guess."""
    from istota.money import config_store

    body, err = await _rule_write_body(request)
    if err is not None:
        return err
    try:
        rule = config_store.update_transaction_rule(user_ctx.db_path, rule_id, **body)
    except config_store.RulesNotMigratedError as exc:
        return _error(str(exc), 409)
    except ValueError as exc:
        return _validation_error(exc)
    if rule is None:
        return _error(f"rule {rule_id} not found", 404)
    return {"status": "ok", "rule": rule}


@router.delete("/config/transaction-rules/{rule_id}")
async def api_transaction_rules_delete(
    rule_id: int,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Delete one rule. A missing id is ``removed: false``, not a 404."""
    from istota.money import config_store

    try:
        removed = config_store.delete_transaction_rule(user_ctx.db_path, rule_id)
    except config_store.RulesNotMigratedError as exc:
        return _error(str(exc), 409)
    return {"status": "ok", "removed": removed}


@router.post("/config/transaction-rules/test")
async def api_transaction_rules_test(
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Classify a made-up transaction and book it for one ledger.

    Returns the classification, the booking (``null`` when the transaction is
    skipped in that ledger) and the trace, including shadowed actions. The
    contra account is ``null`` when no rule set one: the fallback is the
    import's (a profile's ``default_account``, a file's ``--account``).
    Refuses with 409 before the v2 migration, when imports still run v1.
    """
    from istota.money import config_store
    from istota.money.core import rules as rule_engine
    from istota.money.core.transactions import run_rule_test

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    bad = _reject_unknown_rule_keys(body, _TEST_KEYS)
    if bad is not None:
        return bad
    scope, err = _explicit_scope(body)
    if err is not None:
        return err
    try:
        txn = rule_engine.rule_test_transaction(body)
    except ValueError as exc:
        return _validation_error(exc)

    ledger, source = scope
    try:
        report = run_rule_test(
            user_ctx.db_path, txn, ledger=ledger, source=source, ledgers=user_ctx.ledgers or (),
        )
    except config_store.RulesNotMigratedError:
        return _error(_NOT_MIGRATED, 409)
    except ValueError as exc:
        return _validation_error(exc)
    return {"status": "ok", **report}


@router.get("/config/transaction-rules/coverage")
async def api_transaction_rules_coverage(
    field: str = "category",
    limit: int = 500,
    profile: str | None = None,
    user_ctx: UserContext = Depends(get_user_config),
):
    """Distinct source values recent imports carried, and what they posted to.

    ``profile`` scopes the read; absent is every profile, and ``?profile=``
    selects the rows a profile-less sync wrote. Not
    :func:`_resolve_profile_query`, which folds those two together because for
    the *config* accessors ``None`` means the global scope — here it means no
    filter, and reusing the translation would silently answer about every
    ledger whenever the caller asked for the profile-less one.

    ``untraced`` comes back only for ``field=category``
    (:func:`transactions.rule_coverage`, shared with the CLI and the skill).
    """
    from istota.money.core.transactions import rule_coverage

    if user_ctx.db_path is None:
        raise HTTPException(500, "money DB not configured for this user")
    try:
        answer = rule_coverage(
            user_ctx.db_path, field=field, limit=limit, profile=profile,
        )
    except ValueError as exc:
        return _error(str(exc), 400)
    return {"status": "ok", **answer}


@router.post("/config/transaction-rules/preview")
async def api_transaction_rules_preview(
    request: Request,
    limit: int = Query(10, ge=1, le=500),
    offset: int = Query(0, ge=0),
    full: bool = Query(False),
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """How many rows an unsaved rule's conditions match, with a page of them.

    The rows are Monarch's synced rows and the transaction store's imported
    rows together. The editor previews on every edit, so by default only the
    newest rows are read and the answer says it sampled (``sample: true``);
    ``full=true`` reads every stored row, as the CLI and the skill do.
    ``limit`` and ``offset`` page the examples. Takes the rule as the editor
    holds it. Only ``source`` and ``conditions`` decide a match, so actions
    are neither required nor checked: the editor previews while the keyword
    is still being typed. ``enabled`` is ignored too, since the question is
    what the rule would match. Reads stored rows and writes nothing
    (:func:`transactions.rule_preview`, shared with the CLI and the skill).
    """
    from istota.money.core import rules as rule_engine
    from istota.money.core.transactions import rule_preview

    if user_ctx.db_path is None:
        raise HTTPException(500, "money DB not configured for this user")
    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    bad = _reject_unknown_rule_keys(body, rule_engine.RULE_V2_FIELDS)
    if bad is not None:
        return bad
    source = body.get("source", "")
    if not isinstance(source, str):
        return _error("source must be text", 400, field="source")
    try:
        answer = rule_preview(
            user_ctx.db_path, source=source, conditions=body.get("conditions"),
            limit=limit, offset=offset, sample=not full, ledgers=user_ctx.ledgers,
        )
    except ValueError as exc:
        return _validation_error(exc)
    return {"status": "ok", **answer}


@router.get("/config/transaction-rules/vocabulary")
async def api_transaction_rules_vocabulary(
    _user_ctx: UserContext = Depends(get_user_config),
):
    """The condition and action vocabularies the rule editor mirrors.

    `get_user_config` is here for the sign-in check it carries.
    """
    from istota.money.core import categories, rules as rule_engine

    return {
        "status": "ok",
        "fields": list(rule_engine.FIELDS_V2),
        "string_ops": list(rule_engine.STRING_OPS),
        "amount_ops": list(rule_engine.AMOUNT_OPS),
        "ops_by_field": {
            name: list(ops) for name, ops in rule_engine.OPS_BY_FIELD.items()
        },
        "directions": list(rule_engine.DIRECTIONS),
        "actions": list(rule_engine.ACTION_TYPES),
        "book_slots": list(rule_engine.BOOK_SLOTS),
        "kinds": list(categories.KINDS),
    }


# ---------------------------------------------------------------------------
# Categories and tags
# ---------------------------------------------------------------------------


def _validation_error(exc: ValueError) -> JSONResponse:
    """A 400 carrying the body path the error names, when it names one.

    `field` is what lets a form put the message beside the input it is about.
    """
    field = getattr(exc, "field", None)
    if field:
        return _error(str(exc), 400, field=field)
    return _error(str(exc), 400)


def _in_use(exc) -> JSONResponse:
    extra = {"ledgers": exc.ledgers} if exc.ledgers else {}
    return _error(str(exc), 409, rule_ids=exc.rule_ids, **extra)


_DUPLICATE_CATEGORY = "a category with this group and name already exists"
_DUPLICATE_TAG = "a tag with this name already exists"


@router.get("/config/categories")
async def api_categories(
    include_archived: bool = True,
    user_ctx: UserContext = Depends(get_user_config),
):
    from istota.money import config_store

    return {
        "status": "ok",
        "categories": config_store.list_categories(
            user_ctx.db_path, include_archived=include_archived,
        ),
    }


@router.post("/config/categories")
async def api_categories_create(
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    from istota.money import config_store

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    refused = _reject_unknown_rule_keys(body, CATEGORY_FIELDS)
    if refused is not None:
        return refused
    try:
        category = config_store.create_category(user_ctx.db_path, **body)
    except sqlite3.IntegrityError:
        # The duplicate check and the insert are not atomic across processes;
        # the loser of a race hits the unique index.
        return _error(_DUPLICATE_CATEGORY, 400, field="name")
    except ValueError as exc:
        return _validation_error(exc)
    return {"status": "ok", "category": category}


@router.put("/config/categories/{category_id}")
async def api_categories_update(
    category_id: int,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Merge a change onto a category. ``ledger_accounts`` replaces the whole map."""
    from istota.money import config_store

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    refused = _reject_unknown_rule_keys(body, CATEGORY_FIELDS)
    if refused is not None:
        return refused
    try:
        category = config_store.update_category(user_ctx.db_path, category_id, **body)
    except sqlite3.IntegrityError:
        return _error(_DUPLICATE_CATEGORY, 400, field="name")
    except ValueError as exc:
        return _validation_error(exc)
    if category is None:
        return _error(f"category {category_id} not found", 404)
    return {"status": "ok", "category": category}


@router.delete("/config/categories/{category_id}")
async def api_categories_delete(
    category_id: int,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Delete a category, or 409 naming the rules that still use it."""
    from istota.money import config_store

    try:
        removed = config_store.delete_category(user_ctx.db_path, category_id)
    except config_store.InUseError as exc:
        return _in_use(exc)
    return {"status": "ok", "removed": removed}


@router.post("/config/categories/import-accounts")
async def api_categories_import_accounts(
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """One category per open account of a ledger, named and typed from the account.

    Every account must be open in the named ledger. One a category already
    books to, or whose derived name is taken, comes back in ``skipped``.
    """
    from istota.money import config_store

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    unknown = sorted(set(body) - {"ledger", "accounts"})
    if unknown:
        return _error(f"unknown keys: {unknown}", 400)
    ledger = body.get("ledger")
    if not isinstance(ledger, str) or not ledger.strip():
        return _error("ledger is required", 400, field="ledger")
    accounts = body.get("accounts")
    if not isinstance(accounts, list) or not all(isinstance(a, str) for a in accounts):
        return _error("accounts must be a list of accounts", 400, field="accounts")
    try:
        created, skipped = config_store.import_categories_from_ledger(
            user_ctx.db_path, user_ctx.ledgers or [], ledger, accounts,
        )
    except config_store.LedgerNotFoundError as exc:
        return _error(str(exc), 404)
    except config_store.LedgerUnreadableError as exc:
        return _error(str(exc), 500)
    except sqlite3.IntegrityError:
        return _error(_DUPLICATE_CATEGORY, 400)
    except ValueError as exc:
        return _validation_error(exc)
    return {"status": "ok", "created": created, "skipped": skipped}


def _conversion_error(exc: ValueError) -> JSONResponse:
    from istota.money import config_store

    if isinstance(exc, config_store.ConversionConflict):
        return _error(str(exc), 409, rule_id=exc.rule_id)
    if isinstance(exc, config_store.RulesNotMigratedError):
        return _error(str(exc), 409)
    if isinstance(exc, config_store.ConversionRefused):
        return _error(str(exc), 400, cases=exc.cases)
    return _validation_error(exc)


@router.get("/config/categories/convert-monarch")
async def api_categories_convert_monarch_proposal(
    user_ctx: UserContext = Depends(get_user_config),
):
    """The proposal: one entry per Monarch name group, and the rules left as they are."""
    from istota.money import config_store

    try:
        proposal = await asyncio.to_thread(
            config_store.convert_monarch_category_rules, user_ctx.db_path,
        )
    except ValueError as exc:
        return _conversion_error(exc)
    return {"status": "ok", "proposal": proposal}


@router.post("/config/categories/convert-monarch")
async def api_categories_convert_monarch(
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """`{plan}` applies an edited proposal; `{plan, check: true}` only checks it.

    409 for a rule changed since the proposal, 400 with `cases` for a case
    that would book differently, 400 with `field` for a malformed plan.
    """
    from istota.money import config_store

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    unknown = sorted(set(body) - {"plan", "check"})
    if unknown:
        return _error(f"unknown keys: {unknown}", 400)
    if "plan" not in body:
        return _error("plan is required", 400, field="plan")
    check = body.get("check", False)
    if not isinstance(check, bool):
        return _error("check must be a boolean", 400, field="check")
    try:
        result = await asyncio.to_thread(
            config_store.convert_monarch_category_rules, user_ctx.db_path,
            plan=body["plan"], apply=not check,
        )
    except ValueError as exc:
        return _conversion_error(exc)
    return {"status": "ok", "result": result}


@router.get("/config/tags")
async def api_tags(
    include_archived: bool = True,
    user_ctx: UserContext = Depends(get_user_config),
):
    from istota.money import config_store

    return {
        "status": "ok",
        "tags": config_store.list_tags(
            user_ctx.db_path, include_archived=include_archived,
        ),
    }


@router.post("/config/tags")
async def api_tags_create(
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    from istota.money import config_store

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    refused = _reject_unknown_rule_keys(body, TAG_FIELDS)
    if refused is not None:
        return refused
    try:
        tag = config_store.create_tag(user_ctx.db_path, **body)
    except sqlite3.IntegrityError:
        return _error(_DUPLICATE_TAG, 400, field="name")
    except ValueError as exc:
        return _validation_error(exc)
    return {"status": "ok", "tag": tag}


@router.put("/config/tags/{tag_id}")
async def api_tags_update(
    tag_id: int,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Merge a change onto a tag. A rename re-books the rows that carry it,
    and is a 409 while an import holds the lock."""
    from istota.money import intake_ops

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    refused = _reject_unknown_rule_keys(body, TAG_FIELDS)
    if refused is not None:
        return refused
    try:
        answer = await asyncio.to_thread(intake_ops.update_tag, user_ctx, tag_id, **body)
    except intake_ops.ImportBusy as exc:
        return _error(str(exc), 409, busy=True)
    except sqlite3.IntegrityError:
        return _error(_DUPLICATE_TAG, 400, field="name")
    except ValueError as exc:
        return _validation_error(exc)
    if answer["tag"] is None:
        return _error(f"tag {tag_id} not found", 404)
    return {
        "status": "ok", "tag": answer["tag"], "booking": answer["booking"],
        "entries": answer["entries"],
    }


@router.delete("/config/tags/{tag_id}")
async def api_tags_delete(
    tag_id: int,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Delete a tag, or 409 naming the rules that still add it."""
    from istota.money import config_store

    try:
        removed = config_store.delete_tag(user_ctx.db_path, tag_id)
    except config_store.InUseError as exc:
        return _in_use(exc)
    return {"status": "ok", "removed": removed}


# ---------------------------------------------------------------------------
# Ledger routes and import accounts
# ---------------------------------------------------------------------------


def _ledger_keys(user_ctx: UserContext) -> list[str]:
    """The user's ledgers, lowercased, in their order (archived last)."""
    from istota.money import config_store

    ordered = config_store.order_ledgers(user_ctx.db_path, user_ctx.ledgers)
    return [entry["name"].lower() for entry in ordered]


def _ledger_routes_view(user_ctx: UserContext) -> dict:
    """The stored routes, each marked when its ledger or its tag went away.

    With no route (no row taking all or tagged, or only archived ones) the
    first ledger not archived takes everything, and ``default_route`` says so.
    """
    from istota.money import config_store
    from istota.money.core.intake import effective_routes

    routes = config_store.list_ledger_routes(user_ctx.db_path)
    known = set(_ledger_keys(user_ctx))
    archived = {
        t["name"] for t in config_store.list_tags(user_ctx.db_path) if t["archived"]
    }
    default_route = None
    settings = config_store.list_ledger_settings(user_ctx.db_path)
    # With no ledger names, only a stored route can come back.
    if not effective_routes(settings, []):
        fallback = effective_routes(settings, _ledger_keys(user_ctx))
        if fallback:
            default_route = {
                key: fallback[0][key] for key in config_store.LEDGER_ROUTE_FIELDS
            }
    return {
        "status": "ok",
        "routes": [
            {**route, "missing": route["ledger"] not in known,
             "tag_archived": route["tag"] in archived}
            for route in routes
        ],
        "default_route": default_route,
    }


@router.get("/config/ledger-routes")
async def api_ledger_routes(user_ctx: UserContext = Depends(get_user_config)):
    return _ledger_routes_view(user_ctx)


@router.put("/config/ledger-routes")
async def api_ledger_routes_replace(
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Replace the whole route list: ``{"routes": [...]}``, in order."""
    from istota.money import config_store

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    refused = _reject_unknown_rule_keys(body, ("routes",))
    if refused is not None:
        return refused
    if "routes" not in body:
        return _error("routes is required", 400, field="routes")
    try:
        config_store.replace_ledger_routes(
            user_ctx.db_path, body["routes"], known_ledgers=_ledger_keys(user_ctx),
        )
    except ValueError as exc:
        return _validation_error(exc)
    return _ledger_routes_view(user_ctx)


LEDGER_CREATE_FIELDS = ("name", "title", "currency", "starter")


def _ledgers_view(user_ctx: UserContext) -> dict:
    from istota.money import config_store

    return {
        "status": "ok",
        "ledgers": config_store.ledgers_view(user_ctx.db_path, user_ctx.ledgers),
    }


@router.get("/config/ledgers")
async def api_config_ledgers(user_ctx: UserContext = Depends(get_user_config)):
    """Every discovered ledger in order, archived ones included, with counts.

    Loads no ledger; the page asks ``/check?ledger=`` per row.
    """
    return _ledgers_view(user_ctx)


@router.post("/config/ledgers")
async def api_config_ledgers_create(
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Create a ledger file: ``{name, title, currency, starter}``. 409 when taken."""
    from istota.money import config_store, ledger_files

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    refused = _reject_unknown_rule_keys(body, LEDGER_CREATE_FIELDS)
    if refused is not None:
        return refused
    if "name" not in body:
        return _error("name is required", 400, field="name")
    try:
        path = await asyncio.to_thread(
            ledger_files.create_ledger, user_ctx, body["name"],
            title=body.get("title"), currency=body.get("currency"),
            starter=body.get("starter", False),
        )
    except ledger_files.LedgerCheckError as exc:
        return _error(str(exc), 400, field=exc.field, errors=exc.errors)
    except ledger_files.LedgerExistsError as exc:
        return _error(str(exc), 409)
    except ledger_files.LedgerFolderError as exc:
        logger.warning("money_ledger_create_refused error=%s", exc)
        return _error("the ledgers folder cannot be written", 500)
    except ValueError as exc:
        return _validation_error(exc)
    config_store.place_new_ledger(
        user_ctx.db_path, path.stem, known_ledgers=_ledger_keys(user_ctx),
    )
    return {"status": "ok", "ledger": {"name": path.stem, "file": path.name}}


@router.put("/config/ledgers/order")
async def api_config_ledgers_order(
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """``{"ledgers": [name, ...]}``: every unarchived ledger exactly once."""
    from istota.money import config_store

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    refused = _reject_unknown_rule_keys(body, ("ledgers",))
    if refused is not None:
        return refused
    if "ledgers" not in body:
        return _error("ledgers is required", 400, field="ledgers")
    try:
        config_store.set_ledger_order(
            user_ctx.db_path, body["ledgers"], known_ledgers=_ledger_keys(user_ctx),
        )
    except ValueError as exc:
        return _validation_error(exc)
    return _ledgers_view(user_ctx)


@router.post("/config/ledgers/{name}/archive")
async def api_config_ledgers_archive(
    name: str,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Archive a ledger, or 409 listing every reference that holds it."""
    from istota.money import config_store

    try:
        row = config_store.archive_ledger(
            user_ctx.db_path, name, known_ledgers=_ledger_keys(user_ctx),
        )
    except config_store.UnknownLedgerError as exc:
        return _error(str(exc), 404)
    except config_store.LedgerInUseError as exc:
        return _error(str(exc), 409, references=exc.references)
    return {"status": "ok", "ledger": row}


@router.post("/config/ledgers/{name}/unarchive")
async def api_config_ledgers_unarchive(
    name: str,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    from istota.money import config_store

    try:
        row = config_store.unarchive_ledger(
            user_ctx.db_path, name, known_ledgers=_ledger_keys(user_ctx),
        )
    except config_store.UnknownLedgerError as exc:
        return _error(str(exc), 404)
    return {"status": "ok", "ledger": row}


@router.put("/config/ledgers/{name}/tax")
async def api_config_ledgers_tax(
    name: str,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """``{"enabled": bool}``: whether this ledger is the one taxes read.

    Turning it on moves it from any other ledger; turning it off on a ledger
    that does not hold it changes nothing.
    """
    from istota.money import config_store

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    refused = _reject_unknown_rule_keys(body, ("enabled",))
    if refused is not None:
        return refused
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return _error("enabled is true or false", 400, field="enabled")
    known = _ledger_keys(user_ctx)
    if name.strip().lower() not in known:
        return _error(f"no ledger named {name}", 404)
    try:
        if enabled:
            config_store.set_tax_ledger(user_ctx.db_path, name, known_ledgers=known)
        elif config_store.get_tax_ledger(user_ctx.db_path) == name.strip().lower():
            config_store.set_tax_ledger(user_ctx.db_path, None, known_ledgers=known)
    except config_store.UnknownLedgerError as exc:
        return _error(str(exc), 404)
    except ValueError as exc:
        return _validation_error(exc)
    return _ledgers_view(user_ctx)


@router.put("/config/ledgers/{name}/transfers")
async def api_config_ledgers_transfers(
    name: str,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """``{"enabled": bool}``: whether the ledger's transaction list includes
    entries with no Income or Expenses posting."""
    from istota.money import config_store

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    refused = _reject_unknown_rule_keys(body, ("enabled",))
    if refused is not None:
        return refused
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return _error("enabled is true or false", 400, field="enabled")
    try:
        config_store.set_show_transfers(
            user_ctx.db_path, name, enabled, known_ledgers=_ledger_keys(user_ctx),
        )
    except config_store.UnknownLedgerError as exc:
        return _error(str(exc), 404)
    return _ledgers_view(user_ctx)


def _import_account_view(account: dict, known: set[str]) -> dict:
    return {
        **account,
        "missing_ledgers": [name for name in account["ledgers"] if name not in known],
    }


_DUPLICATE_IMPORT_ACCOUNT = "this source account is already mapped"


@router.get("/config/import-accounts")
async def api_import_accounts(
    source: str | None = None,
    user_ctx: UserContext = Depends(get_user_config),
):
    from istota.money import config_store

    from istota.money.core import intake

    known = set(_ledger_keys(user_ctx))
    accounts = config_store.list_import_accounts(user_ctx.db_path)
    return {
        "status": "ok",
        "import_accounts": [
            _import_account_view(account, known)
            for account in accounts
            if source is None or account["source"] == source
        ],
        # Over every account, whatever `source` filters: an overlap is two sources.
        "overlaps": intake.source_overlaps(
            accounts, config_store.list_ledger_settings(user_ctx.db_path), user_ctx.ledgers,
        ),
    }


@router.post("/config/import-accounts")
async def api_import_accounts_create(
    request: Request,
    user: dict = Depends(require_auth),
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Create an import account; ``rebook`` says what became of the stored
    Monarch rows that waited on it (``intake_ops.rebook_unmapped``)."""
    from istota.money import config_store, intake_ops

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    refused = _reject_unknown_rule_keys(
        body, config_store.IMPORT_ACCOUNT_FIELDS + config_store.IMPORT_ACCOUNT_WRITE_OPTIONS,
    )
    if refused is not None:
        return refused
    known = _ledger_keys(user_ctx)
    try:
        answer = await asyncio.to_thread(
            intake_ops.create_import_account, user_ctx,
            framework_config=_framework_config(request), user_id=user["username"], **body,
        )
    except sqlite3.IntegrityError:
        # The uniqueness check and the insert race across processes.
        return _error(_DUPLICATE_IMPORT_ACCOUNT, 400, field="source_account")
    except ValueError as exc:
        return _validation_error(exc)
    return {
        "status": "ok",
        "import_account": _import_account_view(answer["import_account"], set(known)),
        "rebook": answer["rebook"],
    }


@router.put("/config/import-accounts/{account_id}")
async def api_import_accounts_update(
    account_id: int,
    request: Request,
    user: dict = Depends(require_auth),
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Merge a change onto an import account. ``ledgers`` replaces the whole map.

    ``replaces`` (an import account id) ends that account on this one's
    ``starts_on`` in the same write; ``tags`` sets the tags the account's rule adds.
    ``rebook`` is as for the create.
    """
    from istota.money import config_store, intake_ops

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    refused = _reject_unknown_rule_keys(
        body, config_store.IMPORT_ACCOUNT_FIELDS + config_store.IMPORT_ACCOUNT_WRITE_OPTIONS,
    )
    if refused is not None:
        return refused
    known = _ledger_keys(user_ctx)
    try:
        answer = await asyncio.to_thread(
            intake_ops.update_import_account, user_ctx, account_id,
            framework_config=_framework_config(request), user_id=user["username"], **body,
        )
    except sqlite3.IntegrityError:
        return _error(_DUPLICATE_IMPORT_ACCOUNT, 400, field="source_account")
    except ValueError as exc:
        return _validation_error(exc)
    if answer["import_account"] is None:
        return _error(f"import account {account_id} not found", 404)
    return {
        "status": "ok",
        "import_account": _import_account_view(answer["import_account"], set(known)),
        "rebook": answer["rebook"],
    }


@router.delete("/config/import-accounts/{account_id}")
async def api_import_accounts_delete(
    account_id: int,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Delete an import account. A missing id is ``removed: false``, not a 404."""
    from istota.money import config_store

    removed = config_store.delete_import_account(user_ctx.db_path, account_id)
    return {"status": "ok", "removed": removed}


@router.get("/config/export")
async def api_config_export(
    section: str | None = None,
    user_ctx: UserContext = Depends(get_user_config),
):
    """Export DB config as TOML. Returns ``text/plain``."""
    from istota.money import config_store
    import tomli_w

    db_path = user_ctx.db_path
    if section == "invoicing":
        body = config_store.invoicing_to_toml_dict(
            config_store.load_invoicing(db_path),
        )
        text = tomli_w.dumps(_strip_none(body))
    elif section == "tax":
        body = config_store.tax_to_toml_dict(config_store.load_tax(db_path))
        text = tomli_w.dumps(_strip_none(body))
    elif section == "monarch":
        body = config_store.monarch_to_toml_dict(
            config_store.load_monarch(db_path),
        )
        text = tomli_w.dumps(_strip_none(body))
    else:
        combined: dict = {}
        inv = config_store.invoicing_to_toml_dict(
            config_store.load_invoicing(db_path),
        )
        if inv:
            combined["invoicing"] = inv
        tax = config_store.tax_to_toml_dict(config_store.load_tax(db_path))
        if tax.get("tax"):
            combined["tax"] = tax["tax"]
        mon = config_store.monarch_to_toml_dict(
            config_store.load_monarch(db_path),
        )
        if mon.get("monarch"):
            combined["monarch"] = mon["monarch"]
        text = tomli_w.dumps(_strip_none(combined))
    return Response(content=text, media_type="text/plain")


def _strip_none(value):
    if isinstance(value, dict):
        return {k: _strip_none(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_strip_none(v) for v in value]
    return value


# A money config TOML is a few kilobytes; a megabyte is generous.
CONFIG_IMPORT_MAX_BYTES = 1024 * 1024


@router.post("/config/import")
async def api_config_import(
    request: Request,
    section: str | None = None,
    dry_run: int = 0,
    replace: int = 0,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Import a TOML payload (multipart or JSON {text: ...}).

    Returns a per-section list of ``STATE: …`` entries. With ``dry_run=1``
    nothing is written.
    """
    import tomli

    text: str | None = None
    content_type = request.headers.get("content-type", "")
    if "multipart/form-data" in content_type:
        try:
            upload = await read_bounded_upload(
                request, CONFIG_IMPORT_MAX_BYTES,
                too_large=f"config file exceeds {CONFIG_IMPORT_MAX_BYTES} bytes",
            )
        except BodyError as exc:
            return _error(exc.message, exc.status)
        try:
            text = upload.data.decode()
        except UnicodeDecodeError:
            return _error("config file must be UTF-8", 400)
    if text is None:
        try:
            raw_body = await read_bounded_body(request, CONFIG_IMPORT_MAX_BYTES)
        except BodyError as exc:
            return _error(exc.message, exc.status)
        try:
            body = json.loads(raw_body)
        except Exception:
            return JSONResponse({"status": "error", "error": "no payload"}, 400)
        text = body.get("text") if isinstance(body, dict) else None
    if not text:
        return JSONResponse({"status": "error", "error": "no payload"}, 400)

    try:
        parsed = tomli.loads(text)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"status": "error", "error": f"unparseable TOML: {exc}"}, 400,
        )

    sections: list[str] = []
    if section in ("invoicing", "tax", "monarch"):
        sections = [section]
    else:
        invoicing_keys = (
            "companies", "clients", "services", "company",
            "accounting_path", "next_invoice_number", "invoicing",
        )
        if any(k in parsed for k in invoicing_keys):
            sections.append("invoicing")
        if "tax" in parsed:
            sections.append("tax")
        if "monarch" in parsed:
            sections.append("monarch")
    if not sections:
        return JSONResponse(
            {"status": "error", "error": "no recognized sections"}, 400,
        )

    from istota.cli_money import (
        _apply_section_import, _compute_section_diff, _extract_section_data,
    )

    sections_out = []
    for sec in sections:
        section_data = _extract_section_data(parsed, sec)
        if section_data is None:
            continue
        try:
            diff = _compute_section_diff(user_ctx, sec, section_data, bool(replace))
            if not dry_run:
                _apply_section_import(user_ctx, sec, section_data, bool(replace))
        except ValueError as exc:
            return JSONResponse({"status": "error", "error": str(exc)}, 400)
        sections_out.append({
            "section": sec,
            "states": [{"state": s, "message": m} for s, m in diff],
        })

    return {"status": "ok", "dry_run": bool(dry_run), "sections": sections_out}


# ---------------------------------------------------------------------------
# Transaction import: staging, commit, undo, review
#
# Every handler hands its work to `intake_ops` on a worker thread, which
# loads the user's config, holds the import lock around commit, undo and
# retry, and answers. No message here carries a description, payee, amount or
# account string beyond what the row itself already holds for its owner.
# ---------------------------------------------------------------------------

# A Full View export is tens of kilobytes; the cap matches the portfolio's.
TRANSACTION_IMPORT_MAX_BYTES = 25 * 1024 * 1024


def _intake_error(exc: Exception) -> JSONResponse:
    """The response for an intake refusal. Subclasses of ValueError come first."""
    from istota.money import config_store, intake_ops
    from istota.money.core import intake
    from istota.money.core.conversion import layouts, store
    from istota.money.core.conversion.result import ConversionError

    if isinstance(exc, (
        intake.BatchNotFound, intake.TransactionNotFound,
        store.ConversionNotFound, store.LayoutNotFound,
    )):
        return _error(str(exc), 404)
    if isinstance(exc, store.ConversionStateError):
        return _error(str(exc), 409)
    if isinstance(exc, intake_ops.TooManyConversions):
        return _error(str(exc), 429)
    if isinstance(exc, intake_ops.NeedsModel):
        # The one refusal where reading the file as a named source can help.
        return _error(str(exc), 422, needs_model=True)
    if isinstance(exc, (ConversionError, layouts.LayoutError)):
        return _error(str(exc), 422)
    if isinstance(exc, intake.UnmappedAccountsError):
        return _error(str(exc), 409, unmapped_accounts=exc.accounts)
    if isinstance(exc, intake_ops.ImportBusy):
        return _error(str(exc), 409, busy=True)
    if isinstance(exc, intake_ops.ClassifierOff):
        return _error(str(exc), 409)
    if isinstance(exc, config_store.RulesNotMigratedError):
        return _error(_NOT_MIGRATED, 409)
    if isinstance(exc, (intake.BatchStateError, intake.NotADuplicate, intake.ReleaseRefused)):
        return _error(str(exc), 409)
    if isinstance(exc, intake.ApplyPreviewStale):
        return _error(str(exc), 409, stale=True)
    if isinstance(exc, intake.StagingError):
        return _error(str(exc), 400)
    if isinstance(exc, ValueError):
        return _validation_error(exc)
    raise exc


_INTAKE_ERRORS = (LookupError, ValueError, RuntimeError)


async def _intake_call(fn, *args, **kwargs):
    """Run an `intake_ops` call off the event loop: `(answer, None)` or `(None, response)`."""
    try:
        return await asyncio.to_thread(fn, *args, **kwargs), None
    except _INTAKE_ERRORS as exc:
        return None, _intake_error(exc)


def _framework_config(request: Request):
    return getattr(request.app.state, "istota_config", None)


@router.post("/transactions/import")
async def api_transactions_import(
    request: Request,
    source: str | None = None,
    user: dict = Depends(require_auth),
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Take a dropped statement. Writes no ledger.

    Multipart, one part named ``file``. ``?source=`` names the importer when
    detection should not decide. A file a store source reads answers
    ``{batch_id, batch, preview}``; any other statement answers
    ``{conversion}`` (`intake_ops.receive`): ``done`` when converted here,
    ``pending`` while the daemon's model reads it.
    """
    import tempfile

    from istota.lib.filenames import filename_parts
    from istota.money import intake_ops

    try:
        upload = await read_bounded_upload(
            request, TRANSACTION_IMPORT_MAX_BYTES,
            too_large=f"import file exceeds {TRANSACTION_IMPORT_MAX_BYTES} bytes",
        )
    except BodyError as exc:
        return _error(exc.message, exc.status)
    if not upload.data:
        return _error("empty upload", 400)
    _stem, suffix = filename_parts(upload.filename, ascii_only=True)
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(upload.data)
        tmp_path = Path(tmp.name)
    try:
        answer, err = await _intake_call(
            intake_ops.receive, user_ctx, tmp_path, source=source or None,
            filename=upload.filename or "upload",
            framework_config=_framework_config(request), user_id=user["username"],
        )
    finally:
        tmp_path.unlink(missing_ok=True)
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.get("/transactions/import")
async def api_transactions_import_recent(
    limit: int = 20,
    user_ctx: UserContext = Depends(get_user_config),
):
    """``{batches, waiting}``, each newest first.

    ``batches`` are past staging, at most ``limit`` (1 to 100): file imports,
    Monarch syncs and backfill months, by ``kind``. ``waiting`` are the files
    previewed and not committed, each with its ``expires_at``.
    """
    from istota.money import intake_ops
    from istota.money.core import intake

    if not 1 <= limit <= intake.RECENT_BATCHES_MAX:
        return _error(
            f"limit must be between 1 and {intake.RECENT_BATCHES_MAX}", 400, field="limit",
        )
    answer, err = await _intake_call(intake_ops.recent_batches, user_ctx, limit=limit)
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.get("/transactions/import/{batch_id:int}")
async def api_transactions_import_batch(
    batch_id: int,
    user_ctx: UserContext = Depends(get_user_config),
):
    """``{batch, preview}``: the preview while staged, else null and the counts."""
    from istota.money import intake_ops

    answer, err = await _intake_call(intake_ops.batch_answer, user_ctx, batch_id)
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.post("/transactions/import/{batch_id:int}/commit")
async def api_transactions_import_commit(
    batch_id: int,
    request: Request,
    user: dict = Depends(require_auth),
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Commit a staged batch: ``{account_mappings: [...]}`` maps accounts first.

    409 lists the accounts still unmapped, or says another import is running.
    """
    from istota.money import intake_ops

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    refused = _reject_unknown_rule_keys(body, ("account_mappings",))
    if refused is not None:
        return refused
    answer, err = await _intake_call(
        intake_ops.commit, user_ctx, batch_id,
        framework_config=_framework_config(request), user_id=user["username"],
        account_mappings=body.get("account_mappings"),
    )
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.post("/transactions/import/{batch_id:int}/discard")
async def api_transactions_import_discard(
    batch_id: int,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Delete a staged batch, and only a staged one: 409 once it is committed.

    The DELETE below would undo a batch committed since the page listed it.
    """
    from istota.money import intake_ops

    answer, err = await _intake_call(intake_ops.discard, user_ctx, batch_id)
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.post("/transactions/import/{batch_id:int}/retry")
async def api_transactions_import_retry(
    batch_id: int,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Book a committed batch's rows again, after a ledger refused them."""
    from istota.money import intake_ops

    answer, err = await _intake_call(intake_ops.retry, user_ctx, batch_id)
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.delete("/transactions/import/{batch_id:int}")
async def api_transactions_import_undo(
    batch_id: int,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Undo a committed batch; a staged one is deleted. Kept rows are listed."""
    from istota.money import intake_ops

    answer, err = await _intake_call(intake_ops.undo, user_ctx, batch_id)
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.get("/transactions/conversions/{conversion_id:int}")
async def api_transactions_conversion(
    conversion_id: int,
    user_ctx: UserContext = Depends(get_user_config),
):
    """``{conversion}``: its state, checks and first rows; the page polls it."""
    from istota.money import intake_ops

    answer, err = await _intake_call(intake_ops.conversion, user_ctx, conversion_id)
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.post("/transactions/conversions/{conversion_id:int}/stage")
async def api_transactions_conversion_stage(
    conversion_id: int,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Stage a ``done`` conversion: ``{account?, flip_signs?, remember_layout?,
    layout_label?}``. Answers as the upload of a native file does; 409 when
    the conversion is not ``done`` (a second stage among them)."""
    from istota.money import intake_ops

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    refused = _reject_unknown_rule_keys(body, intake_ops.STAGE_CONVERSION_FIELDS)
    if refused is not None:
        return refused
    answer, err = await _intake_call(
        intake_ops.stage_conversion, user_ctx, conversion_id, **body,
    )
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.get("/transactions/conversions/{conversion_id:int}/csv")
async def api_transactions_conversion_csv(
    conversion_id: int,
    account: str | None = None,
    flip_signs: bool = False,
    user_ctx: UserContext = Depends(get_user_config),
):
    """The converted rows as a standard CSV attachment. ``?account=`` and
    ``?flip_signs=`` apply as staging applies them, so the download matches
    what the page shows."""
    from istota.money import intake_ops

    answer, err = await _intake_call(
        intake_ops.conversion_csv, user_ctx, conversion_id,
        account=account, flip_signs=flip_signs,
    )
    if err is not None:
        return err
    filename, text = answer
    return Response(
        text.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


@router.delete("/transactions/conversions/{conversion_id:int}")
async def api_transactions_conversion_delete(
    conversion_id: int,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Cancel a conversion; a staged one is refused (discard its preview)."""
    from istota.money import intake_ops

    answer, err = await _intake_call(intake_ops.cancel_conversion, user_ctx, conversion_id)
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.get("/config/import-layouts")
async def api_import_layouts(user_ctx: UserContext = Depends(get_user_config)):
    """``{layouts}``: saved file layouts, most recently used first."""
    from istota.money import intake_ops

    answer, err = await _intake_call(intake_ops.layouts, user_ctx)
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.patch("/config/import-layouts/{layout_id:int}")
async def api_import_layouts_update(
    layout_id: int,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Rename a saved layout or change its account: ``{label?, account?}``."""
    from istota.money import intake_ops

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    refused = _reject_unknown_rule_keys(body, intake_ops.LAYOUT_FIELDS)
    if refused is not None:
        return refused
    answer, err = await _intake_call(intake_ops.update_layout, user_ctx, layout_id, **body)
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.delete("/config/import-layouts/{layout_id:int}")
async def api_import_layouts_delete(
    layout_id: int,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Delete a saved layout; the next file with its header goes to the model."""
    from istota.money import intake_ops

    answer, err = await _intake_call(intake_ops.delete_layout, user_ctx, layout_id)
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.get("/transactions/imported")
async def api_transactions_imported(
    flag: str | None = None,
    batch: int | None = None,
    ledger: str | None = None,
    limit: int = 100,
    offset: int = 0,
    user_ctx: UserContext = Depends(get_user_config),
):
    """Stored rows, newest first. ``flag`` is a review flag or ``any``;
    ``ledger`` keeps the rows booked, held or excluded in that ledger."""
    from istota.money import intake_ops

    answer, err = await _intake_call(
        intake_ops.list_imported, user_ctx, flag=flag or None, batch_id=batch,
        ledger=ledger or None, limit=limit, offset=offset,
    )
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.get("/transactions/imported/summary")
async def api_transactions_imported_summary(user_ctx: UserContext = Depends(get_user_config)):
    """How many stored rows carry each review flag; ``total`` is the badge."""
    from istota.money import intake_ops

    answer, err = await _intake_call(intake_ops.summary, user_ctx)
    if err is not None:
        return err
    return {"status": "ok", "counts": answer}


@router.post("/transactions/imported/classify-again")
async def api_transactions_imported_classify_again(
    request: Request,
    user: dict = Depends(require_auth),
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Send the failed and uncategorized rows to the classifier again. 409 when it is off."""
    from istota.money import intake_ops

    answer, err = await _intake_call(
        intake_ops.requeue_for_classifier, user_ctx,
        framework_config=_framework_config(request), user_id=user["username"],
    )
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.get("/transactions/imported/{txn_id:int}")
async def api_transactions_imported_one(
    txn_id: int,
    user_ctx: UserContext = Depends(get_user_config),
):
    from istota.money import intake_ops

    answer, err = await _intake_call(intake_ops.get_imported, user_ctx, txn_id)
    if err is not None:
        return err
    return {"status": "ok", "transaction": answer}


@router.patch("/transactions/imported/{txn_id:int}")
async def api_transactions_imported_reclassify(
    txn_id: int,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """The user's classification of one row; every ledger is made to match."""
    from istota.money import intake_ops

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    answer, err = await _intake_call(intake_ops.reclassify, user_ctx, txn_id, body)
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.post("/transactions/imported/{txn_id:int}/preview")
async def api_transactions_imported_preview(
    txn_id: int,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """The entries a reclassify with this body would write, per ledger. No write."""
    from istota.money import intake_ops

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    answer, err = await _intake_call(intake_ops.preview_reclassify, user_ctx, txn_id, body)
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.post("/transactions/imported/{txn_id:int}/accept")
async def api_transactions_imported_accept(
    txn_id: int,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Confirm rows as classified; held bookings are released. ``{ids}`` for bulk."""
    from istota.money import intake_ops

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    refused = _reject_unknown_rule_keys(body, ("ids",))
    if refused is not None:
        return refused
    ids = body.get("ids", [])
    if not isinstance(ids, list) or not all(
        isinstance(i, int) and not isinstance(i, bool) for i in ids
    ):
        return _error("ids must be a list of transaction ids", 400, field="ids")
    wanted = [txn_id] + [i for i in ids if i != txn_id]
    answer, err = await _intake_call(intake_ops.accept, user_ctx, list(dict.fromkeys(wanted)))
    if err is not None:
        return err
    return {"status": "ok", **answer}


async def _ledger_release(request: Request, user_ctx: UserContext, txn_id: int, action):
    """``{ledger, ids?}`` for Book into and Leave out: this row, plus ``ids`` for bulk.

    A row that does not route into the ledger (Book into) or whose booking
    there is the old Monarch sync's is 409, and then no row is changed.
    """
    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    unknown = sorted(set(body) - {"ledger", "ids"})
    if unknown:
        return _error("unknown field(s): " + ", ".join(unknown), 400, field=unknown[0])
    ids = body.get("ids", [])
    if not isinstance(ids, list) or not all(
        isinstance(i, int) and not isinstance(i, bool) for i in ids
    ):
        return _error("ids must be a list of transaction ids", 400, field="ids")
    wanted = list(dict.fromkeys([txn_id, *ids]))
    answer, err = await _intake_call(action, user_ctx, wanted, body.get("ledger"))
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.post("/transactions/imported/{txn_id:int}/book-into")
async def api_transactions_imported_book_into(
    txn_id: int,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Book rows into a ledger they are held or excluded from: ``{ledger, ids?}``."""
    from istota.money import intake_ops

    return await _ledger_release(request, user_ctx, txn_id, intake_ops.book_into)


@router.post("/transactions/imported/{txn_id:int}/leave-out")
async def api_transactions_imported_leave_out(
    txn_id: int,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Keep rows out of a ledger for good: ``{ledger, ids?}``."""
    from istota.money import intake_ops

    return await _ledger_release(request, user_ctx, txn_id, intake_ops.leave_out)


@router.post("/transactions/imported/{txn_id:int}/duplicate")
async def api_transactions_imported_duplicate(
    txn_id: int,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """``{decision: "book" | "discard" | "replace"}`` for a possible duplicate.

    ``replace`` ("Use the new one") is for a row Monarch re-created under a
    new id: the new row books and the old one is skipped.
    """
    from istota.money import intake_ops

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    refused = _reject_unknown_rule_keys(body, ("decision",))
    if refused is not None:
        return refused
    answer, err = await _intake_call(
        intake_ops.decide_duplicate, user_ctx, txn_id, body.get("decision"),
    )
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.get("/transactions/imported/{txn_id:int}/reset-preview")
async def api_transactions_imported_reset_preview(
    txn_id: int,
    user_ctx: UserContext = Depends(get_user_config),
):
    """What ``reset`` with ``{to: "ledger"}`` would write, per diverged
    booking, beside the entry the ledger holds now. No write."""
    from istota.money import intake_ops

    answer, err = await _intake_call(intake_ops.preview_reset, user_ctx, txn_id)
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.post("/transactions/imported/{txn_id:int}/reset")
async def api_transactions_imported_reset(
    txn_id: int,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """``{to: "ledger"}`` re-books entries edited or deleted by hand;
    ``{to: "rules"}`` drops the user's classification for the rules' and the
    classifier's."""
    from istota.money import intake_ops

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    refused = _reject_unknown_rule_keys(body, ("to",))
    if refused is not None:
        return refused
    answer, err = await _intake_call(intake_ops.reset, user_ctx, txn_id, body.get("to"))
    if err is not None:
        return err
    return {"status": "ok", **answer}


@router.post("/config/transaction-rules/{rule_id:int}/apply")
async def api_transaction_rules_apply(
    rule_id: int,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Apply one rule's own actions to the imported rows it matches.

    ``{dry_run, include_user, limit, offset, token}``. The dry run answers
    every change a page at a time (``limit`` from ``offset``), a summary over
    all of them and a ``token``, and writes nothing. Applying needs that token
    back: 409 with ``stale`` when the change set moved since the preview, 400
    without one. ``include_user`` lets the rule add its tags to rows the user
    classified; nothing else of theirs changes.
    """
    from istota.money import intake_ops
    from istota.money.core import intake

    body = await _read_body(request)
    if body is _BODY_INVALID:
        return _bad_body()
    refused = _reject_unknown_rule_keys(
        body, ("dry_run", "include_user", "limit", "offset", "token"),
    )
    if refused is not None:
        return refused
    dry_run = body.get("dry_run", True)
    if not isinstance(dry_run, bool):
        return _error("dry_run must be true or false", 400, field="dry_run")
    token = body.get("token")
    if token is not None and not isinstance(token, str):
        return _error("token must be text", 400, field="token")
    answer, err = await _intake_call(
        intake_ops.apply_rule, user_ctx, rule_id, dry_run=dry_run,
        include_user=body.get("include_user", False),
        limit=body.get("limit", intake.APPLY_PAGE_LIMIT), offset=body.get("offset", 0),
        token=token,
    )
    if err is not None:
        return err
    if answer is None:
        return _error(f"rule {rule_id} not found", 404)
    return {"status": "ok", **answer}


# ---------------------------------------------------------------------------
# Portfolio (positions snapshots)
# ---------------------------------------------------------------------------


def _portfolio_conn(user_ctx: UserContext):
    """Open the per-user money DB for portfolio reads/writes.

    ``resolve_for_user`` → ``ensure_initialised`` has already created the
    schema; tests initialise via ``db.init_db`` themselves.
    """
    from istota.lib import sqlite_util

    if user_ctx.db_path is None:
        raise HTTPException(500, "money DB not configured for this user")
    # No row factory: the portfolio queries index positionally. timeout=5.0 is
    # sqlite3's own default, stated because `open_db` defaults to 30; the
    # explicit 30s busy_timeout is what this connection actually waits on.
    return sqlite_util.connect(
        user_ctx.db_path,
        timeout=5.0,
        row_factory=False,
        busy_timeout_ms=30000,
        foreign_keys=False,
    )


# A Fidelity export is tens of kilobytes; fina's history file grows with every
# snapshot it holds. The CLI import reads a local file and has no cap.
PORTFOLIO_IMPORT_MAX_BYTES = 25 * 1024 * 1024


@router.post("/portfolio/import")
async def api_portfolio_import(
    request: Request,
    dry_run: int = 0,
    replace: int | None = None,
    force: int = 0,
    source: str | None = None,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Import a positions CSV (Fidelity export or fina history file).

    ``?source=<name>`` names an importer-registry source explicitly (the web
    picker's declared intent — a mismatched file errors rather than falling
    back to detection); absent, the format is auto-detected. ``?dry_run=1``
    returns the parse preview without writing. A duplicate (same content
    hash) is a 409 naming the existing snapshot. A same-day snapshot with
    different content returns ``{"status": "date_collision"}`` unless
    ``?replace=<old_id>`` (delete the old one first) or ``?force=1`` (keep
    both) is passed.
    """
    import tempfile

    from istota.money import portfolio
    from istota.money.core.importers import parse_positions_file
    from istota.money.core.importers.positions_base import PositionParseError

    # Read under the cap rather than through `UploadFile`, which has the whole
    # body parsed and spooled before the handler can refuse it (ISSUE-1259).
    try:
        upload = await read_bounded_upload(
            request, PORTFOLIO_IMPORT_MAX_BYTES,
            too_large=f"import file exceeds {PORTFOLIO_IMPORT_MAX_BYTES} bytes",
        )
    except BodyError as exc:
        return _error(exc.message, exc.status)
    raw = upload.data
    if not raw:
        return _error("empty upload", 400)

    with tempfile.NamedTemporaryFile(suffix=".csv", delete=False) as tmp:
        tmp.write(raw)
        tmp_path = Path(tmp.name)
    try:
        try:
            snapshots = parse_positions_file(tmp_path, source or None)
        except PositionParseError as exc:
            return _error(str(exc), 400)

        source_file = upload.filename or "upload.csv"

        if dry_run:
            return {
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
            }

        conn = _portfolio_conn(user_ctx)
        try:
            if replace is not None:
                portfolio.delete_snapshot(conn, replace)
            elif len(snapshots) == 1 and not force:
                # Same-calendar-date collision check (single-export flow only —
                # a fina-history migration legitimately spans many dates).
                snap = snapshots[0]
                if (
                    portfolio._duplicate_result(
                        conn, portfolio.compute_snapshot_hash(snap.rows)
                    )
                    is None
                ):
                    existing = portfolio.find_snapshot_by_date(conn, snap.exported_at)
                    if existing is not None:
                        return {
                            "status": "date_collision",
                            "existing": {
                                "id": existing.id,
                                "exported_at": existing.exported_at,
                                "position_count": existing.position_count,
                            },
                            "position_count": len(snap.rows),
                        }

            results = [
                portfolio.insert_snapshot(conn, s, source_file=source_file)
                for s in snapshots
            ]
        finally:
            conn.close()

        # Auto-classify new symbols after the import commits. Off the event
        # loop (ticker lookups are network I/O), on its own connection
        # (sqlite conns are thread-bound), and fail-soft — a lookup outage
        # leaves symbols in unclassified_symbols, never fails the import.
        for r in results:
            if r["status"] == "ok":
                r.setdefault("auto_classified", [])
        if any(
            r["status"] == "ok" and r.get("unclassified_symbols")
            for r in results
        ):
            try:
                await asyncio.to_thread(
                    _auto_classify_imported, user_ctx, snapshots, results
                )
            except Exception:
                logger.warning(
                    "portfolio auto-classification failed", exc_info=True
                )
    finally:
        tmp_path.unlink(missing_ok=True)

    logger.info(
        "portfolio_import source_file=%s snapshots=%s ok=%s duplicates=%s",
        source_file, len(results),
        sum(1 for r in results if r["status"] == "ok"),
        sum(1 for r in results if r["status"] == "duplicate"),
    )
    if len(results) == 1:
        result = dict(results[0])
        result["source_file"] = source_file
        if result["status"] == "duplicate":
            return JSONResponse(result, status_code=409)
        return result
    from istota.money import portfolio_autoclass

    return {
        "status": "ok",
        "imported": sum(1 for r in results if r["status"] == "ok"),
        "duplicates": sum(1 for r in results if r["status"] == "duplicate"),
        # Hoisted so a client reading the top level sees the classification
        # outcome of a multi-snapshot import (the fina migration) at all.
        **portfolio_autoclass.summarize_auto_results(results),
        "results": results,
    }


@router.get("/portfolio/snapshots")
async def api_portfolio_snapshots(user_ctx: UserContext = Depends(get_user_config)):
    from istota.money import portfolio

    conn = _portfolio_conn(user_ctx)
    try:
        return {"status": "ok", "snapshots": portfolio.list_snapshots(conn)}
    finally:
        conn.close()


@router.get("/portfolio/snapshots/{snapshot_id}")
async def api_portfolio_snapshot_detail(
    snapshot_id: int,
    group: str | None = None,
    user_ctx: UserContext = Depends(get_user_config),
):
    from istota.money import portfolio

    conn = _portfolio_conn(user_ctx)
    try:
        summary = portfolio.snapshot_summary(conn, snapshot_id, group=group)
        if summary is None:
            return _error(f"no snapshot with id {snapshot_id}", 404)
        return {"status": "ok", "summary": summary}
    finally:
        conn.close()


@router.delete("/portfolio/snapshots/{snapshot_id}")
async def api_portfolio_snapshot_delete(
    snapshot_id: int,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    from istota.money import portfolio

    conn = _portfolio_conn(user_ctx)
    try:
        if not portfolio.delete_snapshot(conn, snapshot_id):
            return _error(f"no snapshot with id {snapshot_id}", 404)
        return {"status": "ok", "deleted": snapshot_id}
    finally:
        conn.close()


@router.get("/portfolio/summary")
async def api_portfolio_summary(
    group: str | None = None,
    user_ctx: UserContext = Depends(get_user_config),
):
    """Summary of the latest snapshot; ``summary: null`` when nothing imported."""
    from istota.money import portfolio

    conn = _portfolio_conn(user_ctx)
    try:
        snapshots = portfolio.list_snapshots(conn)
        if not snapshots:
            return {"status": "ok", "summary": None}
        summary = portfolio.snapshot_summary(conn, snapshots[0]["id"], group=group)
        return {"status": "ok", "summary": summary}
    finally:
        conn.close()


@router.get("/portfolio/history")
async def api_portfolio_history(
    group_by: str = "total",
    group: str | None = None,
    user_ctx: UserContext = Depends(get_user_config),
):
    from istota.money import portfolio

    conn = _portfolio_conn(user_ctx)
    try:
        try:
            result = portfolio.history_series(conn, group_by=group_by, group=group)
        except ValueError as exc:
            return _error(str(exc), 400)
        return {"status": "ok", **result}
    finally:
        conn.close()


@router.get("/portfolio/diff")
async def api_portfolio_diff(
    older: int,
    newer: int,
    user_ctx: UserContext = Depends(get_user_config),
):
    from istota.money import portfolio

    conn = _portfolio_conn(user_ctx)
    try:
        diff = portfolio.snapshot_diff(conn, older, newer)
        if diff is None:
            return _error("one or both snapshot ids not found", 404)
        return {"status": "ok", "diff": diff}
    finally:
        conn.close()


@router.get("/portfolio/symbols/{symbol}/history")
async def api_portfolio_symbol_history(
    symbol: str,
    user_ctx: UserContext = Depends(get_user_config),
):
    from istota.money import portfolio

    conn = _portfolio_conn(user_ctx)
    try:
        return {"status": "ok", "history": portfolio.symbol_history(conn, symbol)}
    finally:
        conn.close()


def _account_to_dict(account) -> dict:
    from dataclasses import asdict

    return asdict(account)


@router.get("/portfolio/accounts")
async def api_portfolio_accounts(user_ctx: UserContext = Depends(get_user_config)):
    from istota.money import portfolio

    conn = _portfolio_conn(user_ctx)
    try:
        return {
            "status": "ok",
            "accounts": [_account_to_dict(a) for a in portfolio.list_accounts(conn)],
        }
    finally:
        conn.close()


@router.patch("/portfolio/accounts/{account_id}")
async def api_portfolio_account_patch(
    account_id: int,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    from istota.money import portfolio

    try:
        body = await request.json()
    except Exception:
        return _bad_body()
    if not isinstance(body, dict):
        return _bad_body()
    allowed = {"group", "account_type", "excluded"}
    unknown = set(body) - allowed
    if unknown:
        return _error(f"unknown fields: {', '.join(sorted(unknown))}", 400)
    for key in ("group", "account_type"):
        if key in body:
            if not isinstance(body[key], str) or _CONTROL_CHARS_RE.search(body[key]):
                return _error(f"{key} must be a plain string", 400)
    if "excluded" in body and not isinstance(body["excluded"], bool):
        return _error("excluded must be a boolean", 400)
    if not body:
        return _error("no fields to update", 400)

    conn = _portfolio_conn(user_ctx)
    try:
        ok = portfolio.update_account(
            conn, account_id,
            group=body.get("group"),
            account_type=body.get("account_type"),
            excluded=body.get("excluded"),
        )
        if not ok:
            return _error(f"no account with id {account_id}", 404)
        return {"status": "ok", "account": _account_to_dict(portfolio.get_account(conn, account_id))}
    finally:
        conn.close()


def _auto_classify_imported(user_ctx, snapshots, results) -> None:
    """Runs in a worker thread: mutates each ok result's classification keys.

    One pass across every snapshot the upload produced — a fina history file
    parses into one per export date, and classifying each separately spent
    the whole lookup budget again on every one of them.

    Takes the same per-DB lock the backfill button does, so an import and a
    backfill can't run overlapping lookups for the same symbols. Blocking
    rather than skipping: the other holder is bounded by its own wall-clock
    budget, this already runs off the event loop, and the import has
    committed — the classification is worth waiting for.
    """
    from istota.money import portfolio_autoclass

    with _autoclass_lock(user_ctx):
        conn = _portfolio_conn(user_ctx)
        try:
            auto = portfolio_autoclass.auto_classify_snapshots(
                conn, snapshots,
                allow_lookups=bool(getattr(user_ctx, "autoclass_lookup", True)),
            )
            portfolio_autoclass.apply_auto_results(results, auto)
        finally:
            conn.close()


def _classification_to_dict(cls) -> dict:
    return {
        "symbol": cls.symbol_norm,
        "asset_class": cls.asset_class,
        "sub_class": cls.sub_class,
        "geography": cls.geography,
        "source": cls.source,
        "updated_at": cls.updated_at,
    }


@router.get("/portfolio/classifications")
async def api_portfolio_classifications(user_ctx: UserContext = Depends(get_user_config)):
    from istota.money import portfolio

    conn = _portfolio_conn(user_ctx)
    try:
        return {
            "status": "ok",
            "classifications": [
                _classification_to_dict(c)
                for c in portfolio.list_classifications(conn)
            ],
        }
    finally:
        conn.close()


def _autoclass_lock(user_ctx) -> threading.Lock:
    """One classification lock per money DB, shared by the import path and
    the backfill button.

    The card's own ``disabled`` guards one tab. Two clients, or the card plus
    an in-flight import, otherwise issue overlapping lookups for the same
    symbols — wasteful rather than corrupting now that the write is
    INSERT OR IGNORE, but there is nothing to gain by paying for it twice.
    """
    if user_ctx.db_path is None:
        raise HTTPException(500, "money DB not configured for this user")
    key = str(user_ctx.db_path)
    with _AUTOCLASS_LOCKS_GUARD:
        lock = _AUTOCLASS_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _AUTOCLASS_LOCKS[key] = lock
        return lock


@router.post("/portfolio/classifications/auto")
async def api_portfolio_classifications_auto(
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    """Auto-classify every imported symbol that still resolves to
    Unclassified (the backfill behind the settings-page button)."""
    from istota.money import portfolio_autoclass

    lock = _autoclass_lock(user_ctx)

    def run() -> dict | None:
        # Acquired and released by the worker itself, so the lock's lifetime
        # tracks the work rather than the request: `to_thread` cancels the
        # awaiting future, never the thread, so releasing in the route's
        # `finally` would free the lock on a client disconnect while the
        # lookups it guards were still running.
        if not lock.acquire(blocking=False):
            return None
        try:
            conn = _portfolio_conn(user_ctx)
            try:
                candidates = portfolio_autoclass.candidates_from_positions(conn)
                return portfolio_autoclass.auto_classify_symbols(
                    conn, candidates,
                    allow_lookups=bool(getattr(user_ctx, "autoclass_lookup", True)),
                )
            finally:
                conn.close()
        finally:
            lock.release()

    result = await asyncio.to_thread(run)
    if result is None:
        return _error("auto-classification is already running", 409)
    return {"status": "ok", **result}


@router.put("/portfolio/classifications/{symbol}")
async def api_portfolio_classification_put(
    symbol: str,
    request: Request,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    from istota.money import portfolio

    try:
        body = await request.json()
    except Exception:
        return _bad_body()
    if not isinstance(body, dict):
        return _bad_body()
    allowed = {"asset_class", "sub_class", "geography"}
    unknown = set(body) - allowed
    if unknown:
        return _error(f"unknown fields: {', '.join(sorted(unknown))}", 400)
    for key in allowed:
        value = body.get(key, "")
        if not isinstance(value, str) or _CONTROL_CHARS_RE.search(value):
            return _error(f"{key} must be a plain string", 400)
    if not body.get("asset_class", "").strip():
        return _error("asset_class is required", 400)

    conn = _portfolio_conn(user_ctx)
    try:
        try:
            norm = portfolio.set_classification(
                conn, symbol,
                asset_class=body["asset_class"],
                sub_class=body.get("sub_class", ""),
                geography=body.get("geography", ""),
            )
        except ValueError as exc:
            return _error(str(exc), 400)
        cls = next(
            c for c in portfolio.list_classifications(conn) if c.symbol_norm == norm
        )
        return {"status": "ok", "classification": _classification_to_dict(cls)}
    finally:
        conn.close()


@router.delete("/portfolio/classifications/{symbol}")
async def api_portfolio_classification_delete(
    symbol: str,
    user_ctx: UserContext = Depends(get_user_config),
    _csrf: None = Depends(verify_origin),
):
    from istota.money import portfolio

    conn = _portfolio_conn(user_ctx)
    try:
        if not portfolio.delete_classification(conn, symbol):
            return _error(f"no classification for {symbol}", 404)
        return {"status": "ok"}
    finally:
        conn.close()
