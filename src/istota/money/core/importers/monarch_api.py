"""Monarch Money API fetch operations.

Low-level API calls to Monarch Money. Sync orchestration (dedup, reconciliation,
ledger writes) lives in core.transactions.

Auth: Monarch's web API now enforces Django CSRF on /graphql, so we use
session cookies (session_id + csrftoken) plus Origin/Referer headers via the
vendored client at ``istota.money._vendor.monarch_client``. The user pastes
the cookies once from browser DevTools — they last months on a trusted-device
login.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

from istota.money._vendor.monarch_client import (
    MonarchAPIError,
    MonarchAuthError,
    MonarchClient,
    MonarchCookieAuth,
)
from istota.money.core.models import MonarchConfig


logger = logging.getLogger(__name__)

_PAGE_SIZE = 500


def _build_client(config: MonarchConfig) -> MonarchClient:
    creds = config.credentials
    if not (creds.session_id and creds.csrftoken):
        raise ValueError(
            "Monarch credentials missing: need session_id and csrftoken cookies. "
            "Open app.monarch.com in your browser, copy session_id and csrftoken "
            "from DevTools > Application > Cookies, and store them via the "
            "money settings page or `istota secret ensure --user <user> "
            "--service monarch --key session_id --value-stdin`, then the same "
            "with `--key csrftoken`."
        )
    return MonarchClient(
        MonarchCookieAuth(
            session_id=creds.session_id,
            csrftoken=creds.csrftoken,
        )
    )


async def fetch_monarch_transactions(
    config: MonarchConfig,
    lookback_days: int,
) -> list[dict]:
    """Fetch transactions from Monarch Money API."""
    client = _build_client(config)
    start_date = date.today() - timedelta(days=lookback_days)
    end_date = date.today()
    try:
        results = await _fetch_all_pages(client, start_date, end_date)
    except MonarchAuthError:
        logger.exception("monarch_fetch_failed_auth lookback_days=%s", lookback_days)
        raise
    except Exception:
        logger.exception("monarch_fetch_failed lookback_days=%s", lookback_days)
        raise
    return results


async def fetch_transactions_by_ids(
    config: MonarchConfig,
    transaction_ids: list[str],
) -> dict[str, dict]:
    """Fetch specific transactions from Monarch by ID.

    The Monarch API has no by-id batch endpoint, so we pull a wide window
    and filter locally — same approach as the prior implementation.
    """
    client = _build_client(config)
    start_date = date.today() - timedelta(days=365)
    end_date = date.today()
    try:
        results = await _fetch_all_pages(client, start_date, end_date)
    except MonarchAuthError:
        logger.exception("monarch_fetch_by_ids_failed_auth count=%s", len(transaction_ids))
        raise
    except Exception:
        logger.exception("monarch_fetch_by_ids_failed count=%s", len(transaction_ids))
        raise
    wanted = set(transaction_ids)
    return {txn.get("id"): txn for txn in results if txn.get("id") in wanted}


async def _fetch_all_pages(
    client: MonarchClient,
    start_date: date,
    end_date: date,
) -> list[dict]:
    """Every transaction in the window, paged by ``offset`` up to ``totalCount``.

    A page shorter than ``_PAGE_SIZE`` is not taken as the end while
    ``totalCount`` says there is more, since the server may cap a page below
    the limit asked for. A row seen on an earlier page is dropped: a
    transaction arriving mid-sync, or rows tied on date swapping places
    between requests, shift a row across a page boundary. That can leave one
    row unfetched; it is logged rather than raised, and the next run fetches it.
    """
    results: list[dict] = []
    seen_ids: set[str] = set()
    offset = 0
    while True:
        data = await client.get_transactions(
            start_date=start_date.isoformat(),
            end_date=end_date.isoformat(),
            limit=_PAGE_SIZE,
            offset=offset,
        )
        block = data.get("allTransactions")
        if not isinstance(block, dict):
            raise MonarchAPIError("Monarch response has no allTransactions")
        total = block.get("totalCount")
        if not isinstance(total, int) or isinstance(total, bool):
            raise MonarchAPIError(
                "Monarch response has no totalCount, so the transaction "
                "list cannot be paged to its end"
            )
        page = block.get("results")
        if not isinstance(page, list):
            raise MonarchAPIError("Monarch response has no results list")
        if not page:
            if offset < total:
                raise MonarchAPIError(
                    f"Monarch returned no transactions at offset {offset} "
                    f"of totalCount {total}"
                )
            return results

        added = 0
        for txn in page:
            txn_id = txn.get("id")
            if txn_id:
                if txn_id in seen_ids:
                    continue
                seen_ids.add(txn_id)
            results.append(txn)
            added += 1
        if added == 0:
            raise MonarchAPIError(
                f"Monarch returned the same transactions again at offset "
                f"{offset}; paging is not advancing"
            )

        offset += len(page)
        if offset >= total:
            if len(results) < total:
                logger.warning(
                    "monarch_fetch_overlap fetched=%s total=%s",
                    len(results), total,
                )
            return results
