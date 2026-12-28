"""Task event streaming — a single event infrastructure for every output surface.

The executor produces a typed, persisted stream of ``TaskEvent``s per task.
Consumers (Talk, log channel, push, web SSE, admin) each read that one stream
and format it for their surface — no callback composition, no per-consumer
state threaded through function attributes.

Three layers live here:

1. ``TaskEvent`` — the executor's view of task lifecycle (higher-level than a
   brain's internal events, lower-level than consumer-formatted output).
2. ``EventWriter`` — writes events to the ``task_events`` table (WAL, shared by
   the scheduler and web processes) and notifies in-process subscribers.
3. ``EventSubscriber`` — the consumer protocol. The writer calls ``on_event``
   synchronously in the execution thread; a consumer that needs async delivery
   uses ``asyncio.run`` (the brain guarantees notification runs off any event
   loop — see ``brain/native.py`` ``_emit_progress`` and the spec's Layer 3
   invariant).

The SSE and admin consumers are NOT in-process subscribers: they poll
``task_events`` from the web process. The table is the bus — no IPC, no pubsub.
"""

from __future__ import annotations

import json
import logging
import random
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Literal, Protocol

logger = logging.getLogger("istota.events")

PAYLOAD_MAX_BYTES = 8192

# Event kinds whose text is the user-facing deliverable and must reach the
# stream surface (web chat / REPL) whole, however long — a several-thousand-word
# answer or a long confirmation prompt cannot be clipped (ISSUE-178). The size
# cap still guards every other kind (tool output, progress narration) so a
# runaway tool result can't bloat the event log.
_UNCAPPED_EVENT_KINDS = frozenset({"result", "confirmation", "confirmed"})

# Generic "working on it" progress verbs, surface-agnostic (no markup) so every
# output surface draws from one list. The executor stamps one onto the
# ``task_started`` event so a stream surface (web chat) shows a real verb instead
# of a hardcoded placeholder; the Talk ack picks one too (and italicizes it
# itself). Tool-specific progress comes from ``agent.events._describe_tool_use``,
# not here.
PROGRESS_MESSAGES = [
    "On it...",
    "Hmm...",
    "Heard, chef...",
    "Investigating...",
    "One sec...",
    "Copy that...",
    "Roger...",
    "Considering...",
    "Thinkifying...",
    "Braining...",
    "Improvising...",
    "Jamming...",
    "Riffing...",
    "Grooving...",
    "Beboppin'...",
    "Noodling...",
    "Syncopating...",
    "Comping...",
    "Soloing...",
    # Cephalopod
    "Inking...",
    "Tentacling...",
    "Suckering...",
    "Jetting...",
    "Unfurling...",
    "Chromatophoring...",
    "Squidding...",
    "Grasping...",
    "Probing...",
    "Siphoning...",
    # Cheeky
    "Instigating...",
    "Scheming...",
    "Concocting...",
    "Percolating...",
    "Marinating...",
    "Hatching...",
    "Sleuthing...",
    "Finagling...",
    "Wrangling...",
    "Tinkering...",
    "Rummaging...",
    "Conjuring...",
    "Fermenting...",
    "Machinating...",
    "Gallivanting...",
]


def random_progress_message() -> str:
    """A random surface-agnostic progress verb (plain text, no markup)."""
    return random.choice(PROGRESS_MESSAGES)

EventKind = Literal[
    "task_started",        # executor picked up the task
    "tool_start",          # brain started a tool call
    "tool_end",            # tool call completed (success or failure) — NativeBrain only
    "tool_progress",       # incremental tool output mid-execution — NativeBrain only
    "progress_text",       # intermediate text output from the brain
    "thinking",            # extended thinking / reasoning — stream surfaces only, pruned after result
    "text_delta",          # incremental answer text — stream surfaces only, pruned after result
    "steer",               # the model got a `!steer` note, at this point of the run
    "context_management",  # brain compacted context
    "brain_fallback",      # primary brain was unavailable; the run continues on the fallback
    "confirmation",        # task paused for user confirmation
    "confirmed",           # an approved `confirmation`, relabelled in place by confirmations.approve; never emitted live
    "result",              # final output text
    "error",               # task failed
    "cancelled",           # task was cancelled
    "done",                # terminal event (always last)
]


def _utc_now() -> str:
    """ISO 8601 UTC with millisecond precision and a Z suffix.

    Matches the sortable shape the ``task_events.created_at`` DB default
    produces (``strftime('%Y-%m-%dT%H:%M:%fZ', 'now')``).
    """
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


@dataclass(frozen=True)
class TaskEvent:
    """One event in a task's lifecycle.

    Persisted to the ``task_events`` table. Consumers receive these via the
    event writer and format them for their output surface.

    Payload schemas per kind:

      task_started:        {}
      tool_start:          {"tool_name", "description", "tool_call_id"}
      tool_end:            {"tool_name", "tool_call_id", "success", "duration_ms"}
      tool_progress:       {"tool_name", "tool_call_id", "text"}
      progress_text:       {"text"}
      thinking:            {"text"}
      text_delta:          {"text"}
      steer:               {"text"}
      context_management:  {}
      brain_fallback:      {"primary", "reason", "fallback", "model", "dropped_pin", "text"}
      confirmation:        {"prompt"}
      result:              {"text", "truncated"}
      error:               {"message", "stop_reason"}
      cancelled:           {}
      done:                {"stop_reason", "duration_seconds", "model"?}

    ``brain_fallback`` carries both a structured description and a rendered
    ``text``. The text is composed once, in the executor, because every stream
    surface shows the same sentence and a per-surface formatter is a drift
    surface for wording that has to agree. ``model`` is the model the fallback
    was asked for; it is empty when the fallback runs on its own default, which
    is exactly the case ``dropped_pin`` names — the resolved model is not known
    until the run returns, and the terminal ``done`` event is what carries it.
    """

    task_id: int
    seq: int                  # monotonic per task_id, assigned by the insert
    kind: EventKind
    payload: dict[str, Any]   # kind-specific structured data
    created_at: str           # ISO 8601 UTC


class EventSubscriber(Protocol):
    """Consumer interface for task events."""

    def on_event(self, event: TaskEvent) -> None:
        """Handle a single event. Must not block for long."""
        ...

    def on_finish(self) -> None:
        """Called after the terminal event. Clean up resources."""
        ...


class EventWriter:
    """Writes TaskEvents to the event log and notifies in-process consumers.

    One instance per task execution. ``emit()`` is synchronous: it inserts one
    row, then calls each subscriber's ``on_event`` in line. For ``NativeBrain``
    (events originate on an event loop) the brain dispatches the executor's
    callback — and therefore this whole ``emit`` chain — off the loop via
    ``run_in_executor``, so the synchronous Talk/log subscribers can call
    ``asyncio.run`` without colliding with a running loop (ISSUE-111).
    """

    def __init__(self, task_id: int, db_path: str, *, enabled: bool = True):
        self._task_id = task_id
        self._db_path = db_path
        # Operational kill-switch (config.scheduler.event_log_enabled). When
        # False the DB write is skipped but subscribers are still notified, so
        # Talk progress keeps working with the table offline.
        self._enabled = enabled
        # Resume seq from any rows already logged for this task so it stays
        # monotonic across retries (the log is no longer wiped between attempts).
        # A fresh task has none → 0. Best-effort: a read failure falls back to 0,
        # at worst a seq a client is already past, if the newest rows were pruned.
        self._seq = self._resume_seq() if enabled else 0
        self._start_time = time.monotonic()
        self._subscribers: list[EventSubscriber] = []
        # Kinds this instance has emitted, plus any `emit_once` kind a previous
        # attempt was found to have logged. Only `emit_once` reads it.
        self._emitted_kinds: set[str] = set()

    def _resume_seq(self) -> int:
        try:
            from . import db
            with db.get_db(self._db_path) as conn:
                return db.get_max_task_event_seq(conn, self._task_id)
        except Exception:
            logger.debug("EventWriter seq resume failed", exc_info=True)
            return 0

    def subscribe(self, subscriber: EventSubscriber) -> None:
        self._subscribers.append(subscriber)

    @property
    def subscribers(self) -> list[EventSubscriber]:
        return self._subscribers

    def emit(self, kind: EventKind, payload: dict | None = None) -> TaskEvent:
        self._seq += 1  # a floor: the insert may assign a higher one
        self._emitted_kinds.add(kind)
        payload = dict(payload) if payload else {}

        # Enforce payload size cap (deliverable kinds are exempt — see above).
        payload_json = json.dumps(payload, default=str)
        if kind not in _UNCAPPED_EVENT_KINDS and len(payload_json.encode()) > PAYLOAD_MAX_BYTES:
            payload["_truncated"] = True
            for key in ("text", "summary", "prompt", "message", "description"):
                if key in payload and isinstance(payload[key], str):
                    payload[key] = payload[key][:2000] + "… [truncated]"

        event = TaskEvent(
            task_id=self._task_id,
            seq=self._seq,
            kind=kind,
            payload=payload,
            created_at=_utc_now(),
        )

        # Persist (best-effort — never let a DB hiccup break execution).
        if self._enabled:
            try:
                self._seq = self._write_to_db(event)
                event = replace(event, seq=self._seq)
            except Exception:
                logger.warning(
                    "Failed to persist event %s seq=%d", kind, self._seq, exc_info=True
                )

        # Notify subscribers (best-effort, never block execution on a failure).
        for sub in self._subscribers:
            try:
                sub.on_event(event)
            except Exception:
                logger.debug(
                    "Subscriber %s failed on event %s",
                    type(sub).__name__, kind, exc_info=True,
                )

        return event

    def emit_once(self, kind: EventKind, payload: dict | None = None) -> TaskEvent | None:
        """``emit`` unless this task has already logged an event of this kind.

        For a notice that belongs to the *turn* rather than to the attempt
        (ISSUE-361). A task that fails is retried under the same id and the
        event log spans every attempt, so a per-attempt notice stacks up in the
        transcript: the fallback banner appeared three times for one user
        message, the first naming the real cause and the two behind it
        repeating "cooling down".

        Returns None when suppressed, so a caller can tell the two apart.

        **The one that survives is the first, not the best.** Usually those
        coincide, but not always: the availability breaker is process-wide, so
        a task arriving inside another task's cooldown window is told "cooling
        down" on its own attempt 1, and if the window closes before a later
        attempt that attempt can call the primary for real and fail with a
        reason it could have named. That sentence is dropped. Deduping on the
        reason as well would keep it and is deliberately not done — the
        invariant asked for is one notice per user message *whatever* failed,
        and the reported bug's own shape was one `usage_limit` plus two
        `cooldown`s, which a reason-keyed dedup renders as two.

        **A subscriber must not hang state off a kind passed here**, since the
        event it was doing that work on may not arrive. Two do today and both
        are accounted for: the web reducer settled the open text block at a
        reroute, which is now `task_started`'s job (a retry is that boundary
        whether or not it failed over — `web/src/lib/stores/segments.ts`), and
        the REPL resets its reconcile buffer, which is unreachable because
        `run_task_inline` never retries and the REPL mints a task id per line.

        The lookback costs one read, only on the first call per kind, and only
        until an answer is cached. With the event log switched off
        (``enabled=False``) there is nothing to look back at, so the dedup
        narrows to this attempt — which is the whole stream a surface gets in
        that configuration anyway.

        Only meaningful for a kind nothing prunes: `db.has_task_event_kind`
        says which. Task id is the unit, which is the turn everywhere but one:
        a confirmation re-run resumes the same task after the user has
        answered, so a notice raised before the park is not raised again after
        it. Harmless as it stands — the client re-opens that task's stream from
        seq 0, so the surviving row is replayed and still rendered.
        """
        if kind in self._emitted_kinds:
            return None
        if self._enabled and self._prior_attempt_logged(kind):
            self._emitted_kinds.add(kind)
            return None
        return self.emit(kind, payload)

    def _prior_attempt_logged(self, kind: str) -> bool:
        """Did an earlier attempt of this task log `kind`? Best-effort: an
        unreadable log answers no, so a hiccup costs a repeated notice rather
        than a swallowed one."""
        try:
            from . import db
            with db.get_db(self._db_path) as conn:
                return db.has_task_event_kind(conn, self._task_id, kind)
        except Exception:
            logger.debug("EventWriter emit_once lookback failed", exc_info=True)
            return False

    def finish(self) -> None:
        """Notify every subscriber that the terminal event has been emitted."""
        for sub in self._subscribers:
            try:
                sub.on_finish()
            except Exception:
                logger.debug(
                    "Subscriber %s failed on finish", type(sub).__name__, exc_info=True
                )

    def elapsed_seconds(self) -> float:
        return time.monotonic() - self._start_time

    def _write_to_db(self, event: TaskEvent) -> int:
        """Store ``event`` and return the ``seq`` it was stored under."""
        from . import db
        with db.get_db(self._db_path) as conn:
            return db.append_task_event(
                conn, event.task_id, event.kind, event.payload,
                min_seq=event.seq, created_at=event.created_at,
            )
