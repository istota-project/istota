"""The nightly pass's fact operations: read from the model's answer, and applied.

`parse_fact_ops` reads the FACTS section of the extraction output, and
`apply_fact_ops` writes what it read. An entry stands alone in both: one that
cannot be read or stored is rejected or counted, and the others go on. An entry
adds a fact, or ends, replaces or confirms stored ones by the ids the prompt
showed.

No log line here carries an entry's text, since it is a personal fact.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field

from ..lib.llm_json import candidate_json_blocks, strip_fences
from ..lib.sqlite_util import savepoint
from ..transport.registry import PERSON_SOURCE_TYPES
from .knowledge_graph import (
    FactWrite,
    KnowledgeFact,
    _clean_day,
    audit_rejected,
    confirm_fact,
    ensure_table,
    get_fact,
    get_user_fact,
    gives_other_dates,
    invalidate_fact,
    invalidation_refusal,
    write_fact,
)

logger = logging.getLogger("istota.fact_ops")

# Hard cap on object length. Long objects make near matches unreliable and
# crowd out other prompt context when current facts are loaded back in.
# Matches the prompt instruction ("under 10 words / 100 chars").
MAX_FACT_OBJECT_CHARS = 100

# How many facts one night may end, by `end`, by `replaces` and by a new value
# of a single-valued predicate together.
MAX_FACT_ENDS_PER_NIGHT = 20

_MAX_SQLITE_INT = 2**63 - 1
_MAX_REASON_CHARS = 200
_MAX_AUDITED_ENTRY_CHARS = 1000


@dataclass
class FactChange:
    """A fact added, replaced or ended, each as it stands after the op."""
    new: KnowledgeFact | None  # None for an `end`
    ended: list[KnowledgeFact]  # empty for a plain `add`


@dataclass
class FactOpsReport:
    """What `apply_fact_ops` did. Each op is in one of the first three."""
    # The outcome of an `end` is `ended`. A `source_ref` that was not one of
    # tonight's tasks is None here.
    applied: list[tuple[dict, FactWrite]] = field(default_factory=list)
    rejected: list[dict] = field(default_factory=list)  # as `parse_fact_ops` gives them
    failed: list[dict] = field(default_factory=list)  # ops that raised
    # Rejects of a `replaces`, or of new dates on a stored fact. The `add`
    # itself is in `applied`.
    stored_alone: list[dict] = field(default_factory=list)
    changes: list[FactChange] = field(default_factory=list)  # in the order made


def parse_fact_ops(raw: str) -> tuple[list[dict], list[dict]]:
    """`(ops, rejects)` from the FACTS section's text. Never raises.

    An op is a dict with `op`, the normalized fields of its kind and
    `source_ref`, a task id or None. Dates are passed on as given, whatever
    their type: `write_fact` drops one it cannot read and keeps the fact.

    The ids of `end`, `confirm` and `replaces` are passed on as given too, for
    `apply_fact_ops` to check.

    A reject is `{"entry", "reason"}`. A text that holds no list at all is one
    reject, `unreadable`, with no entry.
    """
    if not raw.strip():
        return [], []
    entries = read_json_list(raw)
    if entries is None:
        entries = _read_bare_entry(raw)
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


def _reject(entry: object, reason: str, detail: str | None = None) -> dict:
    reject = {"entry": entry, "reason": reason}
    return reject if detail is None else {**reject, "detail": detail}


def read_json_list(raw: str) -> list | None:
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


def _read_bare_entry(raw: str) -> list | None:
    """The whole text as one usable entry without its list, or None."""
    try:
        parsed = json.loads(strip_fences(raw))
    except (ValueError, RecursionError):
        return None
    return [parsed] if _read_op(parsed)[0] is not None else None


def _read_op(entry: object) -> tuple[dict | None, str]:
    """`(op, "")`, or `(None, reason)`."""
    if not isinstance(entry, dict):
        return None, "not_an_object"
    kind = entry.get("op")
    if kind is None or kind == "add":
        return _read_add(entry)
    if kind in ("end", "confirm"):
        return _read_edit(kind, entry)
    return None, "unknown_op"


def clean_reason(value: object) -> str | None:
    return " ".join(value.split())[:_MAX_REASON_CHARS] if isinstance(value, str) else None


def _read_edit(kind: str, entry: dict) -> tuple[dict | None, str]:
    if entry.get("id") is None:
        return None, "missing_field"
    op = {"op": kind, "id": entry["id"]}
    if kind == "end":
        op["ended"] = entry.get("ended")
        op["reason"] = clean_reason(entry.get("reason"))
    op["source_ref"] = _task_id(entry.get("source_ref"))
    return op, ""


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
    replaces = entry.get("replaces")
    if not isinstance(replaces, list):
        replaces = [] if replaces is None else [replaces]
    op["replaces"] = replaces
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


def record_rejects(
    conn: sqlite3.Connection, user_id: str, rejects: list[dict], *,
    source_task_id: int | None = None,
) -> None:
    """Write rejects to the facts' audit, each cut to a bounded size."""
    if not rejects:
        return
    ensure_table(conn)
    for reject in rejects:
        entry = reject["entry"]
        try:
            text = json.dumps(entry)
        except (TypeError, ValueError, RecursionError):
            text, entry = "", None
        if len(text) > _MAX_AUDITED_ENTRY_CHARS:
            entry = text[:_MAX_AUDITED_ENTRY_CHARS]
        audit_rejected(conn, user_id, {**reject, "entry": entry}, source_task_id)


class _Rejected(Exception):
    def __init__(self, reason: str, detail: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


@dataclass
class _Night:
    conn: sqlite3.Connection
    user_id: str
    shown_ids: frozenset[int]
    sources: dict[int, str]  # tonight's tasks, with the source type of each
    ends_left: int


def apply_fact_ops(
    conn: sqlite3.Connection,
    user_id: str,
    ops: list[dict],
    *,
    shown_ids: Collection[int],
    tasks: Iterable,
) -> FactOpsReport:
    """Apply each op in its own savepoint. The commit is the caller's.

    `shown_ids` are the facts the prompt carried, and `tasks` the tasks it
    carried. The model read text other people wrote, so what it may end is
    decided here and not by the prompt:

    - An id counts only if it was shown.
    - `end`, `replaces` and `confirm` need a `source_ref` among `tasks`.
    - A fact that did not come from a nightly pass is the user's word. Only a
      task the user wrote ends one, by whichever way it would end.
    - Only a task the user wrote confirms a fact, by `confirm` or by an `add`
      that repeats it.
    - At most `MAX_FACT_ENDS_PER_NIGHT` facts end.

    An `add` whose `replaces` is refused is stored without it, unless storing
    it would itself end a fact it may not. One that repeats a stored fact with
    other dates confirms it, and the dates are reported as not stored.
    """
    report = FactOpsReport()
    if not ops:
        return report
    ensure_table(conn)
    night = _Night(
        conn, user_id, frozenset(shown_ids), {t.id: t.source_type for t in tasks},
        MAX_FACT_ENDS_PER_NIGHT,
    )
    for given in ops:
        ref = given["source_ref"] if given["source_ref"] in night.sources else None
        op = {**given, "source_ref": ref}
        dropped = None
        try:
            with savepoint(conn, "fact_op"):
                if op["op"] == "add":
                    write, ended, dropped = _add(night, op)
                elif op["op"] == "end":
                    write, ended = _end(night, op)
                else:
                    write, ended = _confirm(night, op), []
        except _Rejected as e:
            reject = _reject(given, e.reason, e.detail)
            report.rejected.append(reject)
            record_rejects(conn, user_id, [reject], source_task_id=ref)
            continue
        except Exception as e:
            # The type alone: a message may quote the fact.
            logger.warning(
                "fact_op_failed user=%s op=%s error=%s", user_id, op["op"], type(e).__name__,
            )
            report.failed.append(given)
            continue
        report.applied.append((op, write))
        if dropped is not None:
            reject = _reject(given, dropped.reason, dropped.detail)
            report.stored_alone.append(reject)
            record_rejects(conn, user_id, [reject], source_task_id=ref)
        night.ends_left -= len(ended)
        if ended or write.outcome == "inserted":
            new = get_fact(conn, write.fact_id) if op["op"] == "add" else None
            report.changes.append(FactChange(new, ended))
    return report


def _is_user_turn(night: _Night, ref: int | None) -> bool:
    return ref is not None and night.sources[ref] in PERSON_SOURCE_TYPES


def _check_shown(night: _Night, fact_ids: list) -> None:
    # By type first: True equals 1, and 44.0 equals 44.
    if not all(type(i) is int and i in night.shown_ids for i in fact_ids):
        raise _Rejected("unknown_id")


def _check_ended(night: _Night, fact_ids: list[int], ref: int | None) -> list[KnowledgeFact]:
    """The facts a write has just ended, as they now stand.

    Asked after the write, so that no way of ending a fact is missed. Raising
    rolls the write back.
    """
    facts = [f for i in fact_ids if (f := get_user_fact(night.conn, night.user_id, i))]
    if any(f.source_type != "extracted" for f in facts) and not _is_user_turn(night, ref):
        raise _Rejected("needs_user_turn")
    if len(facts) > night.ends_left:
        raise _Rejected("over_cap")
    return facts


def _add(night: _Night, op: dict) -> tuple[FactWrite, list[KnowledgeFact], _Rejected | None]:
    """The write, what it ended, and what of the op was left out, if anything."""
    dropped = None
    if op["replaces"]:
        try:
            with savepoint(night.conn, "fact_op_replaces"):
                _check_shown(night, op["replaces"])
                if op["source_ref"] is None:
                    raise _Rejected("no_evidence")
                return *_write(night, op, op["replaces"]), None
        except _Rejected as e:
            dropped = e
    write, ended = _write(night, op, [])
    if dropped is None and write.outcome == "confirmed":
        stored = get_fact(night.conn, write.fact_id)
        if gives_other_dates(stored, op["valid_from"], op["valid_until"]):
            dropped = _Rejected("other_dates")
    return write, ended, dropped


def _write(
    night: _Night, op: dict, replaces: list[int],
) -> tuple[FactWrite, list[KnowledgeFact]]:
    ref = op["source_ref"]
    write = write_fact(
        night.conn, night.user_id, op["subject"], op["predicate"], op["object"],
        valid_from=op["valid_from"], valid_until=op["valid_until"],
        source_task_id=ref, source_type="extracted", replaces=replaces,
        refresh=_is_user_turn(night, ref),
    )
    if write.outcome == "refused":
        raise _Rejected(write.reason or "refused")
    return write, _check_ended(night, write.ended, ref)


def _end(night: _Night, op: dict) -> tuple[FactWrite, list[KnowledgeFact]]:
    fact_id, ref = op["id"], op["source_ref"]
    _check_shown(night, [fact_id])
    if ref is None:
        raise _Rejected("no_evidence")
    day = _clean_day(op["ended"])
    if day is None and op["ended"] not in (None, ""):
        raise _Rejected("unreadable_date")
    refusal = invalidation_refusal(night.conn, night.user_id, fact_id, day)
    if refusal is not None:
        raise _Rejected("not_ended", refusal)
    invalidate_fact(
        night.conn, night.user_id, fact_id, day, source_task_id=ref, reason=op["reason"],
    )
    return FactWrite("ended", fact_id, ended=[fact_id]), _check_ended(night, [fact_id], ref)


def _confirm(night: _Night, op: dict) -> FactWrite:
    _check_shown(night, [op["id"]])
    if op["source_ref"] is None:
        raise _Rejected("no_evidence")
    if not _is_user_turn(night, op["source_ref"]):
        raise _Rejected("needs_user_turn")
    if not confirm_fact(night.conn, night.user_id, op["id"]):
        raise _Rejected("not_current")
    return FactWrite("confirmed", op["id"])
