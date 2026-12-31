"""The nightly pass's fact operations: read from the model's answer, and applied.

`parse_fact_ops` reads the FACTS section of the extraction output, and
`apply_fact_ops` writes what it read. An entry stands alone in both: one that
cannot be read or stored is rejected or counted, and the others go on.

No log line here carries an entry's text, since it is a personal fact.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field

from ..lib.llm_json import candidate_json_blocks, strip_fences
from .knowledge_graph import FactWrite, ensure_table, write_fact

logger = logging.getLogger("istota.fact_ops")

# Hard cap on object length. Long objects make near matches unreliable and
# crowd out other prompt context when current facts are loaded back in.
# Matches the prompt instruction ("under 10 words / 100 chars").
MAX_FACT_OBJECT_CHARS = 100

_MAX_SQLITE_INT = 2**63 - 1


@dataclass
class FactOpsReport:
    """What `apply_fact_ops` did, one entry per op in exactly one of the three."""
    applied: list[tuple[dict, FactWrite]] = field(default_factory=list)
    rejected: list[dict] = field(default_factory=list)  # as `parse_fact_ops` gives them
    failed: list[dict] = field(default_factory=list)  # ops that raised


def parse_fact_ops(raw: str) -> tuple[list[dict], list[dict]]:
    """`(ops, rejects)` from the FACTS section's text. Never raises.

    An op is a dict with `op`, the normalized fields of its kind and
    `source_ref`, a task id or None. Dates are passed on as given, whatever
    their type: `write_fact` drops one it cannot read and keeps the fact.

    A reject is `{"entry", "reason"}`. A text that holds no list at all is one
    reject, `unreadable`, with no entry.
    """
    if not raw.strip():
        return [], []
    entries = _read_list(raw)
    if entries is None:
        return [], [_reject(None, "unreadable")]
    ops, rejects = [], []
    for entry in entries:
        op, reason = _read_op(entry)
        if op is None:
            rejects.append(_reject(entry, reason))
        else:
            ops.append(op)
    return ops, rejects


def _reject(entry: object, reason: str) -> dict:
    return {"entry": entry, "reason": reason}


def _read_list(raw: str) -> list | None:
    """The JSON list in the model's text, fenced or among prose, or None."""
    texts = [strip_fences(raw)]
    # A list that may be the inside of a larger structure is not the answer.
    texts += [c.text for c in candidate_json_blocks(raw) if c.whole]
    for text in texts:
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError):
            continue
        if isinstance(parsed, list):
            return parsed
    return None


def _read_op(entry: object) -> tuple[dict | None, str]:
    """`(op, "")`, or `(None, reason)`."""
    if not isinstance(entry, dict):
        return None, "not_an_object"
    kind = entry.get("op")
    if kind is None or kind == "add":
        return _read_add(entry)
    return None, "unknown_op"


def _read_add(entry: dict) -> tuple[dict | None, str]:
    op = {"op": "add"}
    for name in ("subject", "predicate", "object"):
        value = entry.get(name)
        if value is None:
            return None, "missing_field"
        if not isinstance(value, str):
            return None, "not_text"
        value = value.strip().lower()
        if not value:
            return None, "missing_field"
        op[name] = value
    if len(op["object"]) > MAX_FACT_OBJECT_CHARS:
        return None, "object_too_long"
    op["valid_from"] = entry.get("valid_from")
    op["valid_until"] = entry.get("valid_until")
    op["source_ref"] = _task_id(entry.get("source_ref"))
    return op, ""


def _task_id(value: object) -> int | None:
    """A positive task id, or None for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        ref = int(value)
    except (ValueError, OverflowError):
        return None
    return ref if 0 < ref <= _MAX_SQLITE_INT else None


def apply_fact_ops(conn: sqlite3.Connection, user_id: str, ops: list[dict]) -> FactOpsReport:
    """Write each op in its own savepoint. The commit is the caller's."""
    report = FactOpsReport()
    if not ops:
        return report
    ensure_table(conn)
    for op in ops:
        try:
            write = write_fact(
                conn, user_id, op["subject"], op["predicate"], op["object"],
                valid_from=op["valid_from"], valid_until=op["valid_until"],
                source_task_id=op["source_ref"], source_type="extracted",
            )
        except Exception as e:
            # The type alone: a message may quote the fact.
            logger.warning(
                "fact_op_failed user=%s op=%s error=%s", user_id, op["op"], type(e).__name__,
            )
            report.failed.append(op)
            continue
        if write.outcome == "refused":
            report.rejected.append(_reject(op, write.reason or "refused"))
        else:
            report.applied.append((op, write))
    return report
