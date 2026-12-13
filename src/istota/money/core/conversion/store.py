"""Conversions and saved layouts: their rows in the user's `money.db`.

A conversion is a file being turned into a standard CSV. It is its own row
rather than a batch because it exists before there is anything to stage, it
may wait on the daemon, and its account and sign are chosen before staging.
States: `pending` (the bytes in `source_blob`, waiting on the daemon),
`running`, `done` (the rows in `csv_text`), `failed`, and `staged` once a
batch was made from it. Every state change after the insert is a guarded
update (`WHERE id = ? AND state = ...`), so a conversion the user cancelled
during a run takes no result.

`stage_conversion` fills the account, flips the sign when asked and hands the
standard CSV to `intake.stage_file`, all in one `BEGIN IMMEDIATE`.

A saved layout (`money_import_layouts`) is found by its header signature.
Its `account` is an import account's `source_account` string, not a ledger
account, so `account_rename` leaves it alone.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from istota.money.core import intake
from istota.money.core.importers import standard_csv

from . import hints, layouts
from .result import ConversionError, ConvertResult

logger = logging.getLogger(__name__)

STATES = ("pending", "running", "done", "failed", "staged")
KINDS = ("ofx", "pdf", "delimited", "xlsx")
METHODS = ("layout", "model_layout", "ofx", "pdf")
LAYOUT_METHODS = ("layout", "model_layout")
PREVIEW_ROWS = 20
LABEL_MAX = 120
ACCOUNT_MAX = 200
FILENAME_MAX = 255


class ConversionNotFound(LookupError):
    pass


class ConversionStateError(ValueError):
    """The conversion is not in the state the call needs. Safe to show."""


class LayoutNotFound(LookupError):
    pass


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def _label(text: str) -> str:
    label = _one_line(text)
    if not label or "\n" in str(text) or len(label) > LABEL_MAX:
        raise ConversionError(f"A layout's name is one line of 1 to {LABEL_MAX} characters")
    return label


def _account(text: str) -> str:
    account = str(text).strip()
    if not account or "\n" in account or "\r" in account or len(account) > ACCOUNT_MAX:
        raise ConversionError(
            f"Name the account this statement is for: one line of 1 to {ACCOUNT_MAX} characters"
        )
    return account


def _csv_text(result: ConvertResult) -> str:
    out = io.StringIO()
    standard_csv.write_standard_csv(result.rows, out, require_account=False)
    return out.getvalue()


def _result_columns(result: ConvertResult) -> dict:
    if result.method not in METHODS:
        raise ValueError(f"unknown conversion method {result.method!r}")
    checks = {
        **result.checks,
        "accounts_in_file": result.accounts_in_file,
        "account_hint": result.account_hint,
    }
    return {
        "method": result.method,
        "layout_id": result.layout_id,
        "layout_json": result.layout_json,
        "signature": result.signature,
        "label": _one_line(result.label)[:LABEL_MAX],
        "csv_text": _csv_text(result),
        "checks_json": json.dumps(checks),
    }


# -----------------------------------------------------------------------------
# Conversions
# -----------------------------------------------------------------------------


def create_conversion(
    conn: sqlite3.Connection,
    *,
    filename: str,
    data: bytes,
    kind: str,
    result: ConvertResult | None = None,
) -> int:
    """Insert a conversion and answer its id.

    With a `result` (a saved layout, OFX: converted in process) it is `done`
    at once and the bytes are not kept. Without one it is `pending`, holding
    the bytes for the daemon.
    """
    if kind not in KINDS:
        raise ValueError(f"unknown conversion kind {kind!r}")
    now = intake._now()
    columns = {
        "filename": _one_line(filename)[:FILENAME_MAX],
        "sha256": hashlib.sha256(data).hexdigest(),
        "kind": kind,
        "created_at": now,
    }
    if result is None:
        columns.update(state="pending", source_blob=data)
    else:
        columns.update(state="done", finished_at=now, **_result_columns(result))
    names = ", ".join(columns)
    marks = ", ".join("?" * len(columns))
    with intake._write_txn(conn):
        cur = conn.execute(
            f"INSERT INTO money_import_conversions({names}) VALUES ({marks})",
            tuple(columns.values()),
        )
    return cur.lastrowid


def get_conversion(conn: sqlite3.Connection, conversion_id: int) -> dict:
    row = conn.execute(
        "SELECT * FROM money_import_conversions WHERE id = ?", (conversion_id,),
    ).fetchone()
    if row is None:
        raise ConversionNotFound(f"no conversion {conversion_id}")
    return dict(row)


def _sample_rows(csv_text: str | None) -> list[dict]:
    if not csv_text:
        return []
    rows = []
    for record in csv.DictReader(io.StringIO(csv_text, newline="")):
        rows.append(record)
        if len(rows) >= PREVIEW_ROWS:
            break
    return rows


def _previously_imported_at(conn: sqlite3.Connection, conversion: dict) -> str | None:
    row = conn.execute(
        "SELECT b.committed_at FROM money_import_conversions c"
        " JOIN money_import_batches b ON b.id = c.batch_id"
        " WHERE c.sha256 = ? AND c.id != ? AND b.state = 'committed'"
        " ORDER BY b.committed_at DESC LIMIT 1",
        (conversion["sha256"], conversion["id"]),
    ).fetchone()
    return row[0] if row is not None else None


def _standard_accounts(conn: sqlite3.Connection) -> list[str]:
    try:
        rows = conn.execute(
            "SELECT source_account FROM import_accounts WHERE source = ? ORDER BY id",
            (standard_csv.SOURCE_NAME,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [row[0] for row in rows]


def _account_hint(conn: sqlite3.Connection, conversion: dict, checks: dict) -> str:
    """The saved layout's account, else the converter's hint, else one read
    off the filename, else the layout's label."""
    if checks.get("accounts_in_file"):
        return ""
    if conversion["layout_id"] is not None:
        saved = conn.execute(
            "SELECT account FROM money_import_layouts WHERE id = ?", (conversion["layout_id"],),
        ).fetchone()
        if saved is not None and saved[0]:
            return saved[0]
    hint = checks.get("account_hint") or ""
    if hint and hint != conversion["label"]:
        return hint
    from_name = hints.from_filename(conversion["filename"], _standard_accounts(conn))
    return from_name or hint or (conversion["label"] or "")


def conversion_view(conn: sqlite3.Connection, conversion_id: int) -> dict:
    """A conversion as the page reads it: no bytes, the first rows, the checks,
    and the account it is suggested for (`_account_hint`)."""
    conversion = get_conversion(conn, conversion_id)
    checks = json.loads(conversion["checks_json"] or "{}")
    hint = _account_hint(conn, conversion, checks) if conversion["state"] == "done" else ""
    return {
        "id": conversion["id"],
        "filename": conversion["filename"],
        "kind": conversion["kind"],
        "state": conversion["state"],
        "method": conversion["method"],
        "label": conversion["label"],
        "layout_id": conversion["layout_id"],
        "error": conversion["error"],
        "batch_id": conversion["batch_id"],
        "created_at": conversion["created_at"],
        "started_at": conversion["started_at"],
        "finished_at": conversion["finished_at"],
        "checks": checks,
        "accounts_in_file": bool(checks.get("accounts_in_file")),
        "account_hint": hint,
        "rows": _sample_rows(conversion["csv_text"]),
        "previously_imported_at": _previously_imported_at(conn, conversion),
    }


def claim_pending(conn: sqlite3.Connection) -> dict | None:
    """Mark the oldest pending conversion `running` and answer it, bytes and all."""
    with intake._write_txn(conn):
        row = conn.execute(
            "SELECT id FROM money_import_conversions WHERE state = 'pending'"
            " ORDER BY id LIMIT 1",
        ).fetchone()
        if row is None:
            return None
        claimed = conn.execute(
            "UPDATE money_import_conversions SET state = 'running', started_at = ?"
            " WHERE id = ? AND state = 'pending'",
            (intake._now(), row[0]),
        ).rowcount
    if not claimed:
        return None
    return get_conversion(conn, row[0])


def pending_ids(conn: sqlite3.Connection) -> list[int]:
    """The ids of conversions waiting on the daemon, oldest first."""
    return [row[0] for row in conn.execute(
        "SELECT id FROM money_import_conversions WHERE state = 'pending' ORDER BY id",
    )]


def active_count(conn: sqlite3.Connection) -> int:
    """How many conversions wait on the daemon or run there."""
    return conn.execute(
        "SELECT COUNT(*) FROM money_import_conversions WHERE state IN ('pending', 'running')",
    ).fetchone()[0]


def requeue_running(conn: sqlite3.Connection) -> int:
    """Put every `running` conversion back to `pending`, its bytes kept.

    For a run that starts after a daemon restart cut the last one short. Safe
    only where no other run for the user can hold one, which the daemon's
    one-run-per-user gate ensures. Returns how many.
    """
    with intake._write_txn(conn):
        return conn.execute(
            "UPDATE money_import_conversions SET state = 'pending', started_at = NULL"
            " WHERE state = 'running'",
        ).rowcount


def finish_conversion(conn: sqlite3.Connection, conversion_id: int, result: ConvertResult) -> bool:
    """Record a run's rows. False when the conversion is no longer running
    (cancelled meanwhile): nothing is written."""
    columns = _result_columns(result)
    assignments = ", ".join(f"{name} = ?" for name in columns)
    with intake._write_txn(conn):
        updated = conn.execute(
            f"UPDATE money_import_conversions SET {assignments}, state = 'done',"
            " source_blob = NULL, error = '', finished_at = ?"
            " WHERE id = ? AND state = 'running'",
            (*columns.values(), intake._now(), conversion_id),
        ).rowcount
    return bool(updated)


def fail_conversion(conn: sqlite3.Connection, conversion_id: int, error: str) -> bool:
    """Fail a pending or running conversion with a message safe to show."""
    with intake._write_txn(conn):
        updated = conn.execute(
            "UPDATE money_import_conversions SET state = 'failed', error = ?,"
            " source_blob = NULL, finished_at = ?"
            " WHERE id = ? AND state IN ('pending', 'running')",
            (_one_line(error), intake._now(), conversion_id),
        ).rowcount
    return bool(updated)


def delete_conversion(conn: sqlite3.Connection, conversion_id: int) -> None:
    """Cancel a conversion in any state but `staged`, whose batch keeps it."""
    with intake._write_txn(conn):
        deleted = conn.execute(
            "DELETE FROM money_import_conversions WHERE id = ? AND state != 'staged'",
            (conversion_id,),
        ).rowcount
        if not deleted:
            get_conversion(conn, conversion_id)
            raise ConversionStateError("This conversion is staged; discard its preview instead")


def _negated(amount: Decimal) -> Decimal:
    return -amount if amount else Decimal("0.00")


def _staging_file(rows) -> Path:
    fd, name = tempfile.mkstemp(prefix="istota-conversion-", suffix=".csv")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as out:
            standard_csv.write_standard_csv(rows, out)
    except BaseException:
        os.unlink(name)
        raise
    return Path(name)


def _converted_rows(
    conversion: dict, *, account: str, flip_signs: bool, require_account: bool = True,
) -> tuple[list, str]:
    """A conversion's rows with the account filled and every sign flipped when
    asked, and the account used: `stage_conversion` and the download read them
    alike.

    `account` fills every row unless the file named its accounts, and is then
    ignored. With `require_account` false a blank `account` leaves the column
    empty rather than being refused.
    """
    checks = json.loads(conversion["checks_json"] or "{}")
    if checks.get("accounts_in_file"):
        account = ""
    elif require_account or account.strip():
        account = _account(account)
    else:
        account = ""
    parsed = standard_csv.parse_standard_csv_text(
        conversion["csv_text"] or "", default_account=account, require_account=require_account,
    )
    if parsed.errors:
        raise ConversionError(parsed.errors[0].message)
    rows = parsed.rows
    if flip_signs:
        for row in rows:
            row.amount = _negated(row.amount)
    return rows, account


def conversion_csv_text(conversion: dict, *, account: str = "", flip_signs: bool = False) -> str:
    """A conversion's rows as standard CSV text for a download, with the
    account and the sign the page shows, as staging would apply them. A blank
    `account` leaves the column empty when the file named none."""
    rows, _used = _converted_rows(
        conversion, account=account, flip_signs=flip_signs, require_account=False,
    )
    out = io.StringIO()
    standard_csv.write_standard_csv(rows, out, require_account=False)
    return out.getvalue()


def _remember(
    conn: sqlite3.Connection,
    conversion: dict,
    *,
    account: str,
    flip_signs: bool,
    remember_layout: bool,
    layout_label: str | None,
) -> int | None:
    """Save or update the layout a conversion used; answer the layout id."""
    layout_id = conversion["layout_id"]
    if conversion["method"] not in LAYOUT_METHODS or not conversion["layout_json"]:
        return layout_id
    layout = layouts.validate_layout(json.loads(conversion["layout_json"]), None)
    if flip_signs:
        layout = layouts.flip(layout)
    if conversion["method"] == "model_layout":
        if not remember_layout or not conversion["signature"]:
            return layout_id
        if layout_label is not None:
            label = _label(layout_label)
        else:
            label = (conversion["label"] or conversion["filename"] or "Saved layout")[:LABEL_MAX]
        return save_layout(
            conn, signature=conversion["signature"], label=label, layout=layout, account=account,
        )
    if flip_signs and layout_id is not None:
        conn.execute(
            "UPDATE money_import_layouts SET layout_json = ? WHERE id = ?",
            (layouts.layout_to_json(layout), layout_id),
        )
    return layout_id


def stage_conversion(
    conn: sqlite3.Connection,
    conversion_id: int,
    *,
    account: str = "",
    flip_signs: bool = False,
    remember_layout: bool = True,
    layout_label: str | None = None,
) -> intake.StagedBatch:
    """Stage a `done` conversion as a `standard-csv` batch.

    `account` fills every row unless the file named its accounts, and is then
    ignored. `flip_signs` negates every amount, and is saved into the layout.
    A `model_layout` conversion's layout is saved under its signature unless
    `remember_layout` is false; a second save for one signature replaces the
    first. One `BEGIN IMMEDIATE` holds the state check, the batch and the
    state change, so a second caller sees `staged` and is refused.
    """
    path = None
    with intake._write_txn(conn):
        conversion = get_conversion(conn, conversion_id)
        if conversion["state"] == "staged":
            raise ConversionStateError("This conversion is already staged")
        if conversion["state"] != "done":
            raise ConversionStateError(f"This conversion is {conversion['state']}, not done")
        rows, account = _converted_rows(conversion, account=account, flip_signs=flip_signs)
        layout_id = _remember(
            conn, conversion, account=account, flip_signs=flip_signs,
            remember_layout=remember_layout, layout_label=layout_label,
        )
        try:
            path = _staging_file(rows)
            batch = intake.stage_file(
                conn, path, source=standard_csv.SOURCE_NAME, filename=conversion["filename"],
                conversion={
                    "id": conversion_id,
                    "method": conversion["method"],
                    "filename": conversion["filename"],
                    "sha256": conversion["sha256"],
                    "layout_id": layout_id,
                },
            )
        finally:
            if path is not None:
                path.unlink(missing_ok=True)
        conn.execute(
            "UPDATE money_import_conversions SET state = 'staged', batch_id = ?, layout_id = ?"
            " WHERE id = ? AND state = 'done'",
            (batch.batch_id, layout_id, conversion_id),
        )
    logger.info(
        "money_convert_staged conversion=%s batch=%s method=%s",
        conversion_id, batch.batch_id, conversion["method"],
    )
    return batch


def sweep_stale_conversions(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
    max_age: timedelta = intake.STAGED_BATCH_MAX_AGE,
) -> int:
    """Delete conversions not staged within `max_age`, and staged ones whose
    batch is gone (a connection without foreign keys skipped the cascade).
    Returns how many."""
    cutoff = ((now or datetime.now(timezone.utc)) - max_age).strftime(intake._TIME_FORMAT)
    with intake._write_txn(conn):
        swept = conn.execute(
            "DELETE FROM money_import_conversions WHERE (state != 'staged' AND created_at < ?)"
            " OR (state = 'staged' AND batch_id NOT IN (SELECT id FROM money_import_batches))",
            (cutoff,),
        ).rowcount
    if swept:
        logger.info("money_convert_swept conversions=%d", swept)
    return swept


# -----------------------------------------------------------------------------
# Saved layouts
# -----------------------------------------------------------------------------


def find_layout(conn: sqlite3.Connection, signature: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM money_import_layouts WHERE signature = ?", (signature,),
    ).fetchone()
    return dict(row) if row is not None else None


def get_layout(conn: sqlite3.Connection, layout_id: int) -> dict:
    row = conn.execute(
        "SELECT * FROM money_import_layouts WHERE id = ?", (layout_id,),
    ).fetchone()
    if row is None:
        raise LayoutNotFound(f"no saved layout {layout_id}")
    return dict(row)


def save_layout(
    conn: sqlite3.Connection,
    *,
    signature: str,
    label: str,
    layout: layouts.Layout,
    account: str = "",
) -> int:
    """Save a layout under its signature, replacing one saved there before."""
    with intake._write_txn(conn):
        conn.execute(
            "INSERT INTO money_import_layouts(signature, label, layout_json, account, created_at)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(signature) DO UPDATE SET label = excluded.label,"
            " layout_json = excluded.layout_json, account = excluded.account",
            (signature, _label(label), layouts.layout_to_json(layout), account.strip(),
             intake._now()),
        )
        row = conn.execute(
            "SELECT id FROM money_import_layouts WHERE signature = ?", (signature,),
        ).fetchone()
    return row[0]


def list_layouts(conn: sqlite3.Connection) -> list[dict]:
    """Saved layouts, most recently used first, without their JSON."""
    return [
        dict(row) for row in conn.execute(
            "SELECT id, label, account, created_at, last_used_at, use_count"
            " FROM money_import_layouts"
            " ORDER BY COALESCE(last_used_at, created_at) DESC, id DESC",
        )
    ]


def update_layout(
    conn: sqlite3.Connection,
    layout_id: int,
    *,
    label: str | None = None,
    account: str | None = None,
) -> dict:
    """Rename a saved layout or change the account it pre-fills."""
    changes = {}
    if label is not None:
        changes["label"] = _label(label)
    if account is not None:
        changes["account"] = _account(account) if account.strip() else ""
    with intake._write_txn(conn):
        get_layout(conn, layout_id)
        if changes:
            assignments = ", ".join(f"{name} = ?" for name in changes)
            conn.execute(
                f"UPDATE money_import_layouts SET {assignments} WHERE id = ?",
                (*changes.values(), layout_id),
            )
    return get_layout(conn, layout_id)


def delete_layout(conn: sqlite3.Connection, layout_id: int) -> None:
    with intake._write_txn(conn):
        deleted = conn.execute(
            "DELETE FROM money_import_layouts WHERE id = ?", (layout_id,),
        ).rowcount
    if not deleted:
        raise LayoutNotFound(f"no saved layout {layout_id}")


def touch_layout(conn: sqlite3.Connection, layout_id: int) -> None:
    """Count one use of a saved layout."""
    with intake._write_txn(conn):
        conn.execute(
            "UPDATE money_import_layouts SET last_used_at = ?, use_count = use_count + 1"
            " WHERE id = ?",
            (intake._now(), layout_id),
        )
