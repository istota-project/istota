"""An assignment's ledger and the ceilings its budget is held to.

The ledger is read from `task_usage` by `assignment_id`, a column the host
copies from the task row and the model cannot write. `cost_usd` is the
list-price equivalent the usage module computes on every brain, so one number
works across brains.

**What "unmeasured" means here.** `task_usage.cost_usd` is `NOT NULL DEFAULT
0.0`, so an unmeasured run cannot be told apart by its cost. A finished wake is
unmeasured when no usage row for its task has `has_totals = 1`: either no
row was written at all or the run ended before a result frame, which `usage.telemetry` records with `has_totals = 0`. Its own brain's cost counts
as zero (a skill's rows written during it still count, see `_WAKE_ROWS`); `max_wakes` still binds, so an unmeasured brain cannot run forever. A
wake that ended `not_active` never reached a brain and is not counted, toward
`max_wakes` included (ISSUE-1146); an open wake is.

**The floor for one more wake** (ISSUE-853). A wake may overshoot the budget,
so starting one with less left than any wake has ever cost is certain to.
`is_spent` therefore treats the budget as spent once what is left is under the
cheapest measured wake this assignment has run (`cheapest_wake_usd`);
with no measured wake there is no floor. One predicate, so the pre-wake check,
the after-wake check and a top-up's resume agree.

The pre-wake and post-wake enforcement steps that move state belong to `wakes`
and `lifecycle`; this module only reads and checks (`check_before_wake` is the
pre-wake check).
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from istota.assignments import store
from istota.assignments.charter import CharterError

if TYPE_CHECKING:
    from istota.config import AssignmentsConfig

#: States that hold one of the user's `max_active_per_user` places.
COUNTED_STATES = ("sleeping", "active", "waiting", "paused")

#: The usage rows `u` that belong to wake `w`: its task's own, and a row with
#: no task (a skill's model call, `code_review`) written while it was open.
#: One assignment never has two wakes open, so the window names one wake.
_WAKE_ROWS = """
    u.assignment_id = w.assignment_id AND (
        u.task_id = w.task_id
        OR (u.task_id IS NULL AND w.started_at IS NOT NULL
            AND u.created_at >= w.started_at
            AND (w.ended_at IS NULL OR u.created_at <= w.ended_at))
    )
"""


@dataclass(frozen=True)
class Totals:
    cost_usd: float
    wakes: int
    unmeasured_wakes: int
    billed_input_tokens: int
    output_tokens: int
    #: The cost of the cheapest measured wake; None before there is one.
    cheapest_wake_usd: float | None = None


def totals(conn: sqlite3.Connection, assignment_id: int) -> Totals:
    """What the assignment has spent, from `task_usage` and `assignment_wakes`."""
    usage = conn.execute(
        """
        SELECT COALESCE(SUM(cost_usd), 0.0) AS cost,
               COALESCE(SUM(CASE WHEN has_totals = 1 THEN billed_input_tokens ELSE 0 END), 0) AS input,
               COALESCE(SUM(CASE WHEN has_totals = 1 THEN output_tokens ELSE 0 END), 0) AS output
        FROM task_usage WHERE assignment_id = ?
        """,
        (assignment_id,),
    ).fetchone()
    unmeasured = conn.execute(
        """
        SELECT COUNT(*) FROM assignment_wakes w
        WHERE w.assignment_id = ? AND w.ended_at IS NOT NULL
          AND COALESCE(w.outcome, '') != 'not_active'
          AND NOT EXISTS (
              SELECT 1 FROM task_usage u
              WHERE u.assignment_id = w.assignment_id AND u.task_id = w.task_id
                AND u.has_totals = 1
          )
        """,
        (assignment_id,),
    ).fetchone()
    # From the usage rows rather than `assignment_wakes.cost_usd`, so the
    # after-wake check counts the wake being finished, whose row is not yet
    # written. A running wake has no measured row and is left out, and so is a
    # zero sum, which a measured row can carry when the brain reported no cost.
    # "Measured" is the wake's own brain row; a skill's row does not make it so.
    cheapest = conn.execute(
        f"""
        SELECT MIN(cost) FROM (
            SELECT SUM(u.cost_usd) AS cost FROM assignment_wakes w
            JOIN task_usage u ON {_WAKE_ROWS}
            WHERE w.assignment_id = ? AND COALESCE(w.outcome, '') != 'not_active'
            GROUP BY w.id
            HAVING MAX(CASE WHEN u.task_id = w.task_id THEN u.has_totals ELSE 0 END) = 1
               AND SUM(u.cost_usd) > 0
        )
        """,
        (assignment_id,),
    ).fetchone()
    return Totals(
        cost_usd=float(usage["cost"]),
        wakes=store.count_wakes(conn, assignment_id),
        unmeasured_wakes=int(unmeasured[0]),
        billed_input_tokens=int(usage["input"]),
        output_tokens=int(usage["output"]),
        cheapest_wake_usd=float(cheapest[0]) if cheapest[0] is not None else None,
    )


def wake_cost(conn: sqlite3.Connection, wake_id: int) -> float | None:
    """What one wake spent, its skills' model calls included; None with no row."""
    row = conn.execute(
        f"""
        SELECT COUNT(u.id), COALESCE(SUM(u.cost_usd), 0.0) FROM assignment_wakes w
        JOIN task_usage u ON {_WAKE_ROWS}
        WHERE w.id = ?
        """,
        (wake_id,),
    ).fetchone()
    return float(row[1]) if row[0] else None


def remaining(assignment: store.Assignment, spent: Totals) -> dict[str, Any]:
    """Cost and wakes left under the charter's caps, floored at zero."""
    max_cost = float(assignment.budget.get("max_cost_usd") or 0.0)
    max_wakes = int(assignment.budget.get("max_wakes") or 0)
    return {
        "cost_usd": round(max(0.0, max_cost - spent.cost_usd), 4),
        "wakes": max(0, max_wakes - spent.wakes),
    }


def is_spent(assignment: store.Assignment, spent: Totals) -> bool:
    """Whether cost or wakes have reached the charter's cap, or what is left
    is under the cheapest wake so far."""
    max_cost = float(assignment.budget.get("max_cost_usd") or 0.0)
    max_wakes = int(assignment.budget.get("max_wakes") or 0)
    left = max_cost - spent.cost_usd
    floor = spent.cheapest_wake_usd or 0.0
    return left <= 0 or left < floor or spent.wakes >= max_wakes


def check_before_wake(conn: sqlite3.Connection, assignment: store.Assignment) -> bool:
    """Whether the ledger leaves room for one more wake. The caller pauses on False."""
    return not is_spent(assignment, totals(conn, assignment.id))


def topped_up(
    cfg: "AssignmentsConfig",
    budget: dict[str, Any],
    *,
    usd: float | None = None,
    wakes: int | None = None,
) -> dict[str, Any]:
    """The budget with `usd` and `wakes` added to its caps, held to the ceilings.

    Raises `CharterError` (`invalid_charter`, `over_ceiling`). The caller
    passes exactly one of the two.
    """
    new = dict(budget)
    if usd is not None:
        if isinstance(usd, bool) or not isinstance(usd, (int, float)) or not math.isfinite(usd) or usd <= 0:
            raise CharterError("invalid_charter", "a top-up must add more than zero dollars")
        new["max_cost_usd"] = round(float(budget.get("max_cost_usd") or 0.0) + float(usd), 4)
        if new["max_cost_usd"] > cfg.max_cost_usd_per_assignment:
            raise CharterError(
                "over_ceiling",
                f"the cost budget would pass this deployment's ceiling of "
                f"${cfg.max_cost_usd_per_assignment:.2f}",
            )
    if wakes is not None:
        if isinstance(wakes, bool) or not isinstance(wakes, int) or wakes < 1:
            raise CharterError("invalid_charter", "a top-up must add at least one wake")
        new["max_wakes"] = int(budget.get("max_wakes") or 0) + wakes
        if new["max_wakes"] > cfg.max_wakes_per_assignment:
            raise CharterError(
                "over_ceiling",
                f"max_wakes would pass this deployment's ceiling of {cfg.max_wakes_per_assignment}",
            )
    return new


def counted_assignments(
    conn: sqlite3.Connection, user_id: str, *, excluding: int | None = None,
) -> int:
    """The user's assignments holding a `max_active_per_user` place."""
    placeholders = ", ".join("?" for _ in COUNTED_STATES)
    sql = f"SELECT COUNT(*) FROM assignments WHERE user_id = ? AND state IN ({placeholders})"
    params: list[Any] = [user_id, *COUNTED_STATES]
    if excluding is not None:
        sql += " AND id != ?"
        params.append(excluding)
    return int(conn.execute(sql, params).fetchone()[0])


def check_active_limit(
    conn: sqlite3.Connection, cfg: "AssignmentsConfig", user_id: str, assignment_id: int,
) -> None:
    """Raise `CharterError("too_many_active")` when `assignment_id` would pass the cap."""
    others = counted_assignments(conn, user_id, excluding=assignment_id)
    if others >= cfg.max_active_per_user:
        raise CharterError(
            "too_many_active",
            f"this deployment allows {cfg.max_active_per_user} running assignments per user; "
            "pause is not enough, abandon or finish one first",
        )
