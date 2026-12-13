"""What a converter answers: rows, the rows it could not read, and the checks.

Every converter (a layout, OFX, a PDF transcription) produces a
`ConvertResult`, which `store.create_conversion` and `finish_conversion`
write as standard CSV text plus `checks_json`. Nothing in `errors` or
`checks` holds a row's value; the totals are aggregate figures.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Iterable

from istota.money.core.importers.base import NormalizedTransaction, ParseError

_CENTS = Decimal("0.01")


class ConversionError(ValueError):
    """A file that cannot be converted. The message is safe to show.

    `reason` is a fixed code for the daemon's log line, never the message.
    """

    def __init__(self, message: str, *, reason: str = "conversion"):
        super().__init__(message)
        self.reason = reason


@dataclass
class ConvertResult:
    rows: list[NormalizedTransaction] = field(default_factory=list)
    errors: list[ParseError] = field(default_factory=list)
    checks: dict = field(default_factory=dict)
    label: str = ""
    account_hint: str = ""
    accounts_in_file: bool = False
    # How the rows were produced (`store.METHODS`), and for a layout the
    # layout applied, the saved row it came from and the header signature
    # it is saved under.
    method: str = ""
    layout_json: str | None = None
    layout_id: int | None = None
    signature: str = ""


def failed_share(result: ConvertResult) -> float:
    """The share of data lines that did not read: lines with an error over
    those plus the rows read."""
    failed = len({error.line for error in result.errors})
    total = failed + len(result.rows)
    return failed / total if total else 0.0


def error_dicts(errors: Iterable[ParseError]) -> list[dict]:
    return [{"line": e.line, "column": e.column, "message": e.message} for e in errors]


def _decimal(amount) -> Decimal:
    return amount if isinstance(amount, Decimal) else Decimal(str(amount))


def _total(amounts: list[Decimal]) -> str:
    total = sum(amounts, Decimal("0")).quantize(_CENTS)
    return format(total if total else Decimal("0.00"), "f")


def summary_checks(rows: list[NormalizedTransaction], errors: list[ParseError]) -> dict:
    """The checks every converter reports: counts, the date range, the totals."""
    amounts = [_decimal(row.amount) for row in rows]
    outflows = [amount for amount in amounts if amount < 0]
    inflows = [amount for amount in amounts if amount > 0]
    dates = sorted(row.date for row in rows)
    return {
        "rows": len(rows),
        "errors": error_dicts(errors),
        "first_date": dates[0].isoformat() if dates else None,
        "last_date": dates[-1].isoformat() if dates else None,
        "outflow_count": len(outflows),
        "outflow_total": _total(outflows),
        "inflow_count": len(inflows),
        "inflow_total": _total(inflows),
    }
