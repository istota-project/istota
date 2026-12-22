"""Transport registry — built once at scheduler startup, keyed by surface name.

The registry centralizes the ``source_type → surface`` mapping that today is
scattered through ``process_one_task`` and resolves the delivery transport for
a task. Construction does no I/O (``TalkClient.__init__`` only stores
credentials), so callers without a registry in scope — notably
``notifications.send_notification`` — can build one on demand cheaply.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ._types import Transport

if TYPE_CHECKING:
    from .. import db
    from ..config import Config


#: Source types whose result is delivered to no surface at all. An assignment
#: wake's result is the wake row's summary; `resolve_delivery_plan` answers an
#: empty plan for these whatever `output_target` says, and the delivery map
#: below answers `NO_SURFACE` rather than falling through to `talk`.
NO_DELIVERY_SOURCE_TYPES = frozenset({"assignment"})
NO_SURFACE = "none"

#: Source types a person writes from: every transport that takes a turn, and
#: the `istota` CLI, which has none. The one copy of the wide question; what a
#: reply can be routed back to is `routing._INTERACTIVE_SOURCE_TYPES`, narrower.
#: Held to the transports by `tests/test_surface_capability_agreement.py`.
PERSON_SOURCE_TYPES = frozenset(
    {"talk", "email", "web", "sms", "whatsapp", "repl", "istota_file", "cli"}
)


def _surface_for_source_type(source_type: str) -> str:
    """Map a task's ``source_type`` to the delivery surface name.

    ``email`` → ``"email"``; ``repl`` → ``"repl"``; ``web`` → ``"web"`` (a
    stream surface — ``for_task`` resolves it to ``WebTransport``, but an
    interactive web task's *result* still streams over the task_events log, not
    a push: ``resolve_delivery_plan`` short-circuits ``web`` to a stream
    destination, and ``WebTransport`` advertises no progress-ack. The transport's
    ``deliver`` is used only by the routing paths — alerts / log / notifications
    routed to ``web``). Everything else (talk, briefing, scheduled, subtask,
    heartbeat, cli, istota_file, unknown) → ``"talk"``, the existing default,
    except a source type in ``NO_DELIVERY_SOURCE_TYPES``, which names no
    surface (``NO_SURFACE``, which no transport registers).
    """
    if source_type in NO_DELIVERY_SOURCE_TYPES:
        return NO_SURFACE
    if source_type == "email":
        return "email"
    if source_type == "repl":
        return "repl"
    if source_type == "web":
        return "web"
    if source_type == "sms":
        return "sms"
    if source_type == "whatsapp":
        return "whatsapp"
    return "talk"


def task_is_stream_surface(config: "Config", task: "db.Task") -> bool:
    """True when the task's primary surface is stream-class (``web``, ``repl``,
    and any future stream transport).

    The single predicate the executor's delta coalescer and the scheduler's
    delta-prune both gate on, so "which surfaces stream" lives in one place
    (the transport's ``surface_class``) rather than a hardcoded set. Building a
    registry here is cheap — ``make_registry`` does no I/O."""
    transport = make_registry(config).for_task(task)
    return (
        transport is not None
        and getattr(transport.capabilities, "surface_class", "push") == "stream"
    )


# Source types whose stored body is never the raw result: an email task records
# the composed mail (a thread room) or the unwrapped envelope (a private email
# room), a briefing its parsed body. The silent-job `ACTION:` strip is the third
# transformation and is read off `heartbeat_silent`.
_TRANSFORMED_SOURCE_TYPES = frozenset({"email", "briefing"})


def answer_is_stored_verbatim(task: "db.Task") -> bool:
    """Whether every room this task stores into will hold its raw result
    unchanged (#659).

    Decided once, from the task alone, because the live stream needs the answer
    before the result exists: it gates the `text_delta` preview
    (`task_streams_answer`) and whether the terminal `result` frame carries
    text at all. Where it is False, a follower sees progress and then the room's
    stored row, and neither the preview nor the `result` frame carries the raw
    result, which on an email thread is the host's private note. (With
    `[scheduler] progress_show_text` on, a brain's text blocks still reach the
    log as `progress_text`; that setting is off by default.) Keep this in step with the
    body-selection chain in `scheduler.process_one_task`; a new transformation
    there that is missing here shows a live view the store contradicts.

    A declinable task (#675) is False too: until it finishes nobody knows
    whether it stores anything, and a decline must leave the room as if the
    bot never looked, so no answer text streams ahead of the stored row."""
    if getattr(task, "heartbeat_silent", False) or getattr(task, "declinable", False):
        return False
    return (task.source_type or "") not in _TRANSFORMED_SOURCE_TYPES


def task_streams_answer(config: "Config", task: "db.Task") -> bool:
    """Whether answer and reasoning text stream live as `text_delta` and
    `thinking`: a stream surface whose stored body is the result unchanged."""
    return task_is_stream_surface(config, task) and answer_is_stored_verbatim(task)


def result_event_payload(task: "db.Task", result: str) -> dict:
    """The terminal `result` frame. It carries the answer only where the store
    keeps it verbatim; otherwise a follower takes the body from the room's
    stored row, or shows nothing when there is none (#659)."""
    if answer_is_stored_verbatim(task):
        return {"text": result, "truncated": False}
    return {"truncated": False}


class TransportRegistry:
    """Holds the enabled transports and resolves one for a task."""

    def __init__(self, transports: dict[str, Transport]):
        self._by_name = transports

    def get(self, name: str) -> Transport | None:
        return self._by_name.get(name)

    def for_task(self, task: "db.Task") -> Transport | None:
        """Resolve the primary delivery transport for a task by surface name
        derived from ``source_type``. Returns None if that surface is disabled."""
        return self._by_name.get(_surface_for_source_type(task.source_type))

    def pollers(self) -> list[Transport]:
        """Transports that participate in inbound polling (all registered
        transports — each owns its own cadence)."""
        return list(self._by_name.values())

    def names(self) -> list[str]:
        return list(self._by_name.keys())

    def routable_names(self) -> list[str]:
        """Names of surfaces a user can deliberately route to (a briefing
        output, a default destination, an alert route). Excludes self-routing
        surfaces (``istota_file``, ``repl``) whose ``user_routable`` is False —
        they still validate on the wire, they're just never UI-offered."""
        return [
            name for name, t in self._by_name.items()
            if getattr(t.capabilities, "user_routable", True)
        ]


def make_registry(config: "Config") -> TransportRegistry:
    """Build the registry from config. No network on construction.

    Four are gated on their own ``enabled`` flag — talk, email, sms and
    whatsapp — and four are registered unconditionally: ntfy, istota_file, repl
    and web, whose per-user gating happens in their ``resolve_target`` /
    ``deliver`` rather than at construction. Adding a surface is one more entry
    here plus the transport class.

    The eight registrations are also the subject of a drift guard
    (``tests/test_docs_inventories.py``), which reads them out of this
    function's *source* rather than calling it — a registry built from a
    default ``Config`` is missing the four gated ones. A ninth transport
    therefore wants a line in ``docs/development/internals/overview.md`` and, if
    anything arrives over it, the input-channel diagram in ``docs/index.md``.
    """
    from .email import EmailTransport
    from .istota_file import IstotaFileTransport
    from .ntfy import NtfyTransport
    from .repl import ReplTransport
    from .sms import SmsTransport
    from .talk import TalkTransport
    from .web import WebTransport
    from .whatsapp import WhatsAppTransport

    transports: dict[str, Transport] = {}
    if config.talk.enabled:
        transports["talk"] = TalkTransport(config)
    if config.email.enabled:
        transports["email"] = EmailTransport(config)
    if config.sms.enabled:
        transports["sms"] = SmsTransport(config)
    if config.whatsapp.enabled:
        transports["whatsapp"] = WhatsAppTransport(config)
    transports["ntfy"] = NtfyTransport(config)
    transports["istota_file"] = IstotaFileTransport(config)
    transports["repl"] = ReplTransport(config)
    transports["web"] = WebTransport(config)
    return TransportRegistry(transports)
