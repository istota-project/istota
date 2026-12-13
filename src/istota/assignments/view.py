"""One assignment as a reader sees it: the board `assignment show` prints and the
Assignments page draws, so the two cannot hold different copies of it.

Plain functions over the caller's connection. They import inside the function, as the
skill's handlers do, because the skills package imports every skill and this module with
it, and a skill CLI's start should not pay for the wake machinery.
"""

from __future__ import annotations

from typing import Any

DEFAULT_SHOW_WAKES = 3
MAX_SHOW_WAKES = 20
SUMMARY_SHOW_CHARS = 2000


def summary(assignment) -> dict:
    return {
        "id": assignment.id,
        "slug": assignment.slug,
        "title": assignment.title,
        "state": assignment.state,
        "state_reason": assignment.state_reason,
        "waiting_on": assignment.waiting_on,
        "deadline": assignment.deadline,
        "next_wake_at": assignment.next_wake_at,
        "cadence_minutes": assignment.cadence_minutes,
        "budget": assignment.budget,
        "auto_complete": assignment.auto_complete,
        "model": assignment.model,
        "effort": assignment.effort,
        "directory": assignment.dir_relpath,
        "created_at": assignment.created_at,
        "activated_at": assignment.activated_at,
        "closed_at": assignment.closed_at,
    }


def rewrite(conn, config, assignment_id: int) -> str:
    """Commit, then re-render `CHARTER.md`; the DB is the authority either way."""
    from istota.assignments import charter

    conn.commit()
    return charter.rewrite_charter_file(config, conn, assignment_id)


def wake_due(conn, config, assignment_id: int) -> str | None:
    """Whether the next gate tick wakes it, and why: a wait an inbox event has
    already ended reads `inbox`, not stuck (ISSUE-853)."""
    from istota.assignments import store, wakes

    current = store.get_assignment(conn, assignment_id)
    return wakes.wake_due(conn, config, current) if current is not None else None


def state_result(conn, config, assignment, **extra: Any) -> dict:
    conn.commit()
    return {
        "status": "ok", "assignment": summary(assignment),
        "wake_due": wake_due(conn, config, assignment.id), **extra,
    }


def changed(conn, config, assignment, **extra: Any) -> dict:
    from istota.assignments import store

    rendered = rewrite(conn, config, assignment.id)
    current = store.get_assignment(conn, assignment.id)
    return {
        "status": "ok", "assignment": summary(current),
        "wake_due": wake_due(conn, config, assignment.id),
        "charter": rendered, **extra,
    }


def still_paused(conn, assignment) -> dict:
    """What a top-up answers beside its result when a budget pause stays in place,
    because it left less than a wake costs (ISSUE-853). Empty otherwise."""
    from istota.assignments import budget

    if assignment.state != "paused" or assignment.state_reason != "budget":
        return {}
    spent = budget.totals(conn, assignment.id)
    return {
        "still_paused": {
            "remaining": budget.remaining(assignment, spent),
            "cheapest_wake_usd": spent.cheapest_wake_usd,
        },
    }


def ledger(conn, assignment) -> dict:
    from istota.assignments import budget

    spent = budget.totals(conn, assignment.id)
    return {
        "cost_usd": round(spent.cost_usd, 4),
        "wakes": spent.wakes,
        "unmeasured_wakes": spent.unmeasured_wakes,
        "billed_input_tokens": spent.billed_input_tokens,
        "output_tokens": spent.output_tokens,
        "remaining": budget.remaining(assignment, spent),
        "cheapest_wake_usd": spent.cheapest_wake_usd,
    }


#: A home room with no name of its own, by the surface it is on.
_UNNAMED_HOME = {
    "web": "your web chat",
    "talk": "your Talk chat",
    "whatsapp": "your WhatsApp chat",
    "sms": "your SMS chat",
}


def home_room(conn, assignment) -> dict | None:
    """Where notices are posted: None with no home room, else the room, its
    surface (None when it no longer qualifies), its label, and whether a post
    would go there now. The column is kept when the room stops qualifying, so
    ``usable`` is asked at read time, as each post asks it."""
    from istota import db
    from istota.notifications.resolvers.assignment import room_href
    from istota.rooms.private_replies import own_room_destination, room_label

    token = assignment.home_room
    if not token:
        return None
    dest = own_room_destination(conn, token, assignment.user_id)
    room = db.get_room(conn, token)
    if dest is not None:
        fallback = _UNNAMED_HOME.get(dest.surface, "your chat")
    else:
        fallback = "an unnamed room" if room is not None else "a room that is gone"
    return {
        "token": token,
        "surface": dest.surface if dest is not None else None,
        "label": room_label(room, fallback=fallback),
        "usable": dest is not None,
        "href": room_href(token) if dest is not None else None,
    }


#: Why a room was refused as a home room: the CLI's `home` and the page's picker.
HOME_ROOM_REFUSAL = (
    "that room can't be the home room: it has to be your own private web, Talk, "
    "WhatsApp or SMS chat, read by nobody else"
)


def home_room_choices(conn, user_id: str) -> list[dict]:
    """The rooms a home room may be set to: every room of the user's that
    `own_room_destination` accepts now, as ``{token, surface, label}``.

    The user's member rooms, hidden ones included since a post still lands
    there, plus their WhatsApp and SMS chats, which `routing.private_phone_room`
    finds without a membership row. Nothing is created.
    """
    from istota import db
    from istota.rooms.private_replies import own_room_destination, room_label
    from istota.transport.routing import private_phone_room

    candidates = [room.token for room in db.list_member_rooms(conn, user_id, include_dismissed=True)]
    for surface in ("whatsapp", "sms"):
        token = private_phone_room(conn, surface, user_id)
        if token:
            candidates.append(token)
    choices: list[dict] = []
    seen: set[str] = set()
    for token in candidates:
        dest = own_room_destination(conn, token, user_id)
        if dest is None or dest.room_token in seen:
            continue
        seen.add(dest.room_token)
        label = room_label(db.get_room(conn, dest.room_token),
                           fallback=_UNNAMED_HOME.get(dest.surface, "your chat"))
        choices.append({"token": dest.room_token, "surface": dest.surface, "label": label})
    return choices


def _completes_on_confirm(assignment, items) -> set[int]:
    """The item whose confirmation would complete the assignment: the last open
    confirmed one of an activated, live assignment. Whether it does also takes
    the mechanical checks, run fresh at the time, so this is "may complete",
    which is what the page warns about before the click (ISSUE-1297)."""
    if assignment.state in ("draft", "completed", "abandoned"):
        return set()
    open_confirmed = [i.id for i in items if i.kind == "confirmed" and i.status != "confirmed"]
    return set(open_confirmed) if len(open_confirmed) == 1 else set()


def show(conn, config, assignment, *, wake_count: int | None = None) -> dict:
    from istota.assignments import charter, store, wakes
    from istota.assignments.prompt import UNTRUSTED_NOTICE

    limit = max(0, min(wake_count if wake_count is not None else DEFAULT_SHOW_WAKES, MAX_SHOW_WAKES))
    items = store.list_items(conn, assignment.id)
    frozen = store.list_frozen(conn, assignment.id)
    recent = store.list_wakes(conn, assignment.id, limit=limit) if limit else []
    completes = _completes_on_confirm(assignment, items)
    return {
        "assignment": summary(assignment),
        "wake_due": wake_due(conn, config, assignment.id),
        "wake_running": store.running_wake(conn, assignment.id) is not None,
        "completion_after_wake": wakes.user_completion_pending(conn, assignment.id),
        "charter": charter.render(assignment, items, frozen),
        "ledger": ledger(conn, assignment),
        "items": [
            {"id": i.id, "position": i.position, "kind": i.kind, "text": i.text, "status": i.status,
             "detail": i.detail, "checked_at": i.checked_at, "completes": i.id in completes}
            for i in items
        ],
        "frozen": [{"id": f.id, "name": f.name, "value": f.value} for f in frozen],
        "open_handoffs": [
            {"id": a.id, "text": a.text, "report": a.report_spec, "due_at": a.due_at, "created_at": a.created_at}
            for a in store.list_actions(conn, assignment.id, status="open")
        ],
        "wakes": [
            {"seq": w.seq, "fired_by": w.fired_by, "started_at": w.started_at, "ended_at": w.ended_at,
             "outcome": w.outcome, "cost_usd": w.cost_usd, "progress_signals": w.progress_signals,
             "summary": (w.summary or "")[:SUMMARY_SHOW_CHARS] or None,
             "summary_truncated": len(w.summary or "") > SUMMARY_SHOW_CHARS}
            for w in recent
        ],
        "home_room": home_room(conn, assignment),
        "notice": UNTRUSTED_NOTICE,
    }
