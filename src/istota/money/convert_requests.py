"""Statement conversion, handed from the web process to the daemon.

A file no parser and no saved layout reads is inserted as a `pending`
conversion holding its bytes (`conversion/store.py`), and the caller leaves a
request here, in the reserved `shared_kv` namespace `_money_convert`. The
daemon's `money-convert-request` gate runs one background thread per user
with a request, so one user has at most one run. The web process carries no
provider credentials and makes no long call, so the model is called from the
daemon, as for the classifier pass (`classify_requests.py`, ISSUE-697).

The request is a wake-up, not a work list. A run first puts every `running`
conversion of its user back to `pending`, since only a run cut short by a
restart can have left one (the gate allows no other run for that user), then
takes the pending conversions oldest first: it marks one `running`, converts
its bytes and writes the result with an update guarded on `running`, so a
conversion the user cancelled meanwhile (its row deleted) takes nothing. The
conversion row is the answer the page reads; the requests are answered once
the run has been through every pending conversion. With
`[money] statement_conversion` off, each pending conversion fails with a
message saying so.

A PDF's bytes are written to a file in `{temp_dir}/.money-convert/`
(`sandbox/daemon_staging.py`), because `pdftotext` takes a path, and removed
in a `finally` once its page text is read (`convert.PdfSettings`). That
directory is bound into no task, for the reason `health/extract_requests.py`
gives for `.health-extract`.

Keys are `request:<user_id>:<conversion_id>`; the request rows (queue,
pending users, answered, sweep) are `kv_requests`'. Nothing here logs a
description, amount, account string or filename.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Callable

from istota.money import kv_requests

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

NAMESPACE = "_money_convert"
_LOG_PREFIX = "money_convert"
GATE_PREFIX = "money-convert-request:"
ORIGIN = "money_statement_conversion"
LABEL = "Money statement conversion"
#: Conversions one user may have waiting or running.
MAX_PENDING_CONVERSIONS = 3

STAGING_DIR_NAME = ".money-convert"

CONVERSION_OFF = "Statement conversion is turned off"
CONVERSION_FAILED = "Conversion failed"


@dataclass
class RunResult:
    done: int = 0
    failed: int = 0
    dropped: int = 0
    requeued: int = 0


def _settings(config: "Config"):
    from istota.config import MoneyModuleConfig

    return getattr(config, "money", None) or MoneyModuleConfig()


def queue_conversion(config: "Config", user_id: str, conversion_id: int) -> str | None:
    """Ask the daemon to run `user_id`'s pending conversions. Returns the
    request key, or None when conversion is off or the user already holds
    `MAX_PENDING_CONVERSIONS` requests (the conversion still runs with them,
    since a run takes every pending conversion)."""
    if not _settings(config).statement_conversion:
        return None
    key = kv_requests.queue_request(
        config, NAMESPACE, user_id, conversion_id, {"conversion_id": conversion_id},
        max_pending=MAX_PENDING_CONVERSIONS,
    )
    if key is not None:
        logger.info("money_convert_queued user=%s conversion=%s", user_id, conversion_id)
    return key


def pending_users(config: "Config") -> list[str]:
    """The users with a request waiting (`kv_requests.pending_users`)."""
    return kv_requests.pending_users(config, NAMESPACE, log_prefix=_LOG_PREFIX)


def poll_money_convert_requests(
    config: "Config", spawn: Callable[[str, Callable[[], object]], object],
) -> None:
    """The `money-convert-request` gate's body: one read, then one `spawn`
    per user with a request, named `money-convert-request:<user>`, so the
    scheduler's in-flight registry keeps one run per user. Never raises."""
    try:
        users = pending_users(config)
    except sqlite3.OperationalError as exc:
        logger.debug("money_convert_poll_skipped reason=%s", exc)
        return
    except Exception:  # noqa: BLE001 - a raise here takes the dispatch loop
        logger.warning("money_convert_poll_failed", exc_info=True)
        return
    for user_id in users:
        spawn(GATE_PREFIX + user_id, lambda user_id=user_id: answer_user(config, user_id))


def _record_answered(config: "Config", user_id: str) -> None:
    kv_requests.record_answered(config, NAMESPACE, user_id, log_prefix=_LOG_PREFIX)


def sweep_answered(
    config: "Config", user_id: str, *, now: datetime | None = None,
    max_age: timedelta = kv_requests.ANSWER_RETENTION,
) -> int:
    """Delete `user_id`'s answered keys older than `max_age`. Returns how many."""
    return kv_requests.sweep_answered(config, NAMESPACE, user_id, now=now, max_age=max_age)


def _narrow_completer(config: "Config", user_id: str) -> Callable[[str], str | None]:
    settings = _settings(config)
    return kv_requests.narrow_completer(
        config, user_id, model=settings.statement_model,
        timeout=settings.statement_timeout_seconds, origin=ORIGIN, label=LABEL,
    )


def _logged(
    completer: Callable[[str], str | None], user_id: str, conversion_id: int,
) -> Callable[[str], str | None]:
    """The completer, logging each call that comes back with no answer."""
    attempt = 0

    def _call(prompt: str) -> str | None:
        nonlocal attempt
        attempt += 1
        reply = None
        try:
            reply = completer(prompt)
            return reply
        finally:
            if reply is None:
                logger.warning(
                    "money_convert_model_failed user=%s conversion=%s attempt=%d",
                    user_id, conversion_id, attempt,
                )

    return _call


def _fail(conn, user_id: str, conversion_id: int, message: str, reason: str) -> bool:
    from istota.money.core.conversion import store

    failed = store.fail_conversion(conn, conversion_id, message)
    logger.info(
        "money_convert_failed user=%s conversion=%s reason=%s", user_id, conversion_id, reason,
    )
    return failed


def _known_accounts(db_path) -> tuple[str, ...]:
    """The `source_account` of each `standard-csv` import account, for a PDF's
    account hint. Empty when they cannot be read."""
    from istota.money import config_store
    from istota.money.core.importers.standard_csv import SOURCE_NAME

    try:
        accounts = config_store.list_import_accounts(db_path, source=SOURCE_NAME)
    except Exception as exc:  # noqa: BLE001 - a hint is not worth a failed conversion
        logger.warning("money_convert_accounts_unread err=%s", type(exc).__name__)
        return ()
    return tuple(account["source_account"] for account in accounts)


def _pdf_settings_factory(config: "Config", db_path) -> Callable[[], object]:
    """Builds `convert.PdfSettings` when a run first meets a PDF, so a run
    with none makes no staging directory and reads no import accounts."""
    from istota.money.core.conversion import convert
    from istota.sandbox.daemon_staging import staging_dir

    def _build() -> convert.PdfSettings:
        return convert.PdfSettings(
            staging=staging_dir(config, STAGING_DIR_NAME),
            max_pages=_settings(config).statement_max_pages,
            known_accounts=_known_accounts(db_path),
        )

    return _build


def convert_pending(
    conn: sqlite3.Connection, completer: Callable[[str], str | None], *, user_id: str,
    pdf_settings: Callable[[], object] | None = None,
) -> RunResult:
    """One run over the pending conversions in a user's `money.db`.

    A conversion that fails is failed with its message and the run goes on
    with the next; an unexpected exception fails it with `CONVERSION_FAILED`.
    `pdf_settings` builds the `convert.PdfSettings` a PDF needs; without it a
    PDF fails plainly.
    """
    from istota.money.core.conversion import convert, layouts, store

    result = RunResult(requeued=store.requeue_running(conn))
    pdf = None
    while True:
        conversion = store.claim_pending(conn)
        if conversion is None:
            break
        conversion_id = conversion["id"]
        try:
            data = conversion["source_blob"]
            if data is None:
                raise ValueError("a pending conversion holds no bytes")
            if conversion["kind"] == convert.PDF and pdf is None and pdf_settings is not None:
                pdf = pdf_settings()
            converted = convert.convert_with_model(
                bytes(data), conversion["kind"], _logged(completer, user_id, conversion_id),
                pdf=pdf,
            )
        except convert.ConversionError as exc:
            if _fail(conn, user_id, conversion_id, str(exc), exc.reason):
                result.failed += 1
            continue
        except layouts.LayoutError as exc:
            if _fail(conn, user_id, conversion_id, str(exc), "layout"):
                result.failed += 1
            continue
        except Exception:  # noqa: BLE001 - one conversion's failure is not the run's
            logger.error(
                "money_convert_error user=%s conversion=%s", user_id, conversion_id,
                exc_info=True,
            )
            if _fail(conn, user_id, conversion_id, CONVERSION_FAILED, "error"):
                result.failed += 1
            continue
        if store.finish_conversion(conn, conversion_id, converted):
            result.done += 1
            logger.info(
                "money_convert_done user=%s conversion=%s method=%s rows=%d errors=%d",
                user_id, conversion_id, converted.method, len(converted.rows),
                len(converted.errors),
            )
        else:
            result.dropped += 1
            logger.info("money_convert_dropped user=%s conversion=%s", user_id, conversion_id)
    return result


def _fail_all_pending(conn: sqlite3.Connection, user_id: str) -> RunResult:
    """With conversion switched off: every waiting conversion fails, saying so."""
    from istota.money.core.conversion import store

    result = RunResult(requeued=store.requeue_running(conn))
    while True:
        conversion = store.claim_pending(conn)
        if conversion is None:
            return result
        if _fail(conn, user_id, conversion["id"], CONVERSION_OFF, "off"):
            result.failed += 1


def answer_user(
    config: "Config", user_id: str, *, completer: Callable[[str], str | None] | None = None,
) -> RunResult | None:
    """Run the user's pending conversions and answer their requests. Runs on
    the gate's background thread. Never raises."""
    from istota.money._loader import UserNotFoundError, resolve_for_user
    from istota.money.db import get_db

    try:
        try:
            ctx = resolve_for_user(user_id, config)
        except UserNotFoundError:
            # A removed user, or money switched off: nothing will ever run.
            logger.info("money_convert_user_gone user=%s", user_id)
            _record_answered(config, user_id)
            return None
        with get_db(ctx.db_path) as conn:
            if not _settings(config).statement_conversion:
                result = _fail_all_pending(conn, user_id)
            else:
                result = convert_pending(
                    conn, completer or _narrow_completer(config, user_id), user_id=user_id,
                    pdf_settings=_pdf_settings_factory(config, ctx.db_path),
                )
    except Exception:  # noqa: BLE001 - a background run; the request stays for the next tick
        logger.error("money_convert_run_failed user=%s", user_id, exc_info=True)
        return None
    logger.info(
        "money_convert_run user=%s done=%d failed=%d dropped=%d requeued=%d",
        user_id, result.done, result.failed, result.dropped, result.requeued,
    )
    _record_answered(config, user_id)
    _queue_late_arrivals(config, ctx.db_path, user_id)
    return result


def _queue_late_arrivals(config: "Config", db_path, user_id: str) -> None:
    """Queue again for a conversion inserted after the run's last claim, whose
    request the answer above has just moved. Never raises."""
    from istota.money.core.conversion import store
    from istota.money.db import get_db

    try:
        with get_db(db_path) as conn:
            late = store.pending_ids(conn)
        for conversion_id in late:
            queue_conversion(config, user_id, conversion_id)
    except Exception as exc:  # noqa: BLE001 - the next upload queues a request anyway
        logger.warning("money_convert_requeue_failed user=%s err=%s", user_id, type(exc).__name__)
