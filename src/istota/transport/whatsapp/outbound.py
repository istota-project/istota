"""Rendering, the service window, the outbound ledger and delivery state.

Everything between a finished answer and a Cloud API call, and the rule the
whole module is shaped by: **one Meta message per logical output, and no
automatic resend, ever**. The Cloud API has no application idempotency token,
so a timeout cannot be settled by asking — a resend would either duplicate a
private answer or duplicate a confirmation prompt, and both are worse than a
visible `unknown` an operator can read.

That gives the order of operations. A row is inserted `pending` and *committed*
before anything reaches the network, `claimed_at` is set by a conditional
update so two workers cannot both take one logical output, `attempted_at` is
stamped immediately before the call, and the outcome is written back. A crash
anywhere after the claim leaves a row that no later call will send again.

The gates in front of that are ordered cheapest-and-most-certain first, and the
order is not cosmetic: a user who opted out must be refused before a closed
window is reported about them, because the second is an operator alert and the
first is the user's own choice.

The cost controls sit in the same two places. **The monthly attempt cap is
reserved by the claim**, inside the same immediate transaction, so two workers
cannot both take the last free slot; and the **billable circuit** is tripped by
a status callback, which is evidence after the fact rather than authorization
before it — the message that revealed the charge has already been sent.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import sqlite3
import unicodedata
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from ... import db
from ...config import WHATSAPP_FREE_GUARD_MAX_ATTEMPTS, Config
from ...lib.markdown_plain import outside_urls
from . import message_fingerprint
from ._types import (
    LOCAL_TERMINAL_STATES,
    WhatsAppDeliveryEvent,
    WhatsAppDeliveryRecord,
    WhatsAppParkedStatus,
    WhatsAppSendRequest,
    WhatsAppSendResult,
)

if TYPE_CHECKING:
    # Type-checking only, and that is the seam property rather than an import
    # style: this module is the common send path, and it reaches a provider
    # through the adapter record it is handed. Nothing Meta-specific is
    # importable from here at run time — `tests/test_whatsapp_providers.py`
    # holds that as a drift guard, because the two lines that used to reach
    # `.client` were the whole of what "behind the seam" had to remove.
    from .providers._types import WhatsAppProviderAdapter, WhatsAppProviderCaps

logger = logging.getLogger(__name__)

#: Meta's own cap on a text message body, in Unicode characters.
WHATSAPP_TEXT_LIMIT = 4096

#: The cap on an **interactive** message's body, which is a quarter of the
#: plain-text one. A message carrying quick-reply buttons is a different Cloud
#: API object with a different limit, and rendering a confirmation prompt
#: against the text limit means Meta refuses every question longer than this
#: with a 4xx — a definite failure, so the row reads `failed`, the question is
#: never asked, and the task sits parked until it expires. The model's answer
#: is unbounded, so that is the ordinary case rather than an edge one.
WHATSAPP_INTERACTIVE_BODY_LIMIT = 1024

#: What one body parameter of an approved utility template may carry. Well
#: under Meta's own limit, because the surrounding fixed template text counts
#: too and istota does not know how long the operator's wording is.
TEMPLATE_PARAMETER_LIMIT = 900

#: Meta allows a free-form service message within 24 hours of the user's last
#: message. Five minutes of that is given back: the stored timestamp is Meta's
#: clock rather than ours, the send happens some time after the decision, and a
#: send Meta refuses at the boundary is a wasted call with a scary error code.
SERVICE_WINDOW = timedelta(hours=23, minutes=55)

TRUNCATION_SUFFIX = "\n\n[Reply shortened. Send a narrower follow-up.]"

#: How long a status callback may sit in `whatsapp_parked_status` before it is
#: pruned unread. The race it covers is the gap between the Cloud API reply and
#: the `meta_message_id` write one statement later, so the real window is
#: sub-second and this is three orders of magnitude of slack. What it is
#: actually sized against is the *other* end: a send killed between its claim
#: and its settle leaves an in-flight row nothing will ever clear, and while
#: one of those exists every unmatched status parks. Fifteen minutes bounds
#: what that can accumulate without ever being short enough to drop a status
#: belonging to a send that is genuinely still in flight.
PARKED_STATUS_WINDOW = timedelta(minutes=15)

#: The row states no automatic path may leave. `LOCAL_TERMINAL_STATES` holds
#: the six istota decided on its own; `failed` is Meta's, and the four that
#: mean Meta took the message are here for the same reason — a row that reached
#: the provider must never be offered to the provider a second time.
_NO_RESEND = frozenset(LOCAL_TERMINAL_STATES) | {
    "failed", "accepted", "sent", "delivered", "read",
}

#: A row no status callback may move. The six local decisions plus `failed`:
#: each of them is a settled account of what happened, and a late callback
#: about a message istota never sent (or sent and saw fail) is a duplicate.
_TERMINAL_FOR_STATUS = frozenset(LOCAL_TERMINAL_STATES) | {"failed"}

#: The same set as a stable sequence and its placeholder run, for the one place
#: it has to reach SQL. A `frozenset` has no order, so binding it directly
#: would produce a different parameter order per process and make the SQL
#: unreadable in a log; sorted once here keeps the statement fixed.
_TERMINAL_FOR_STATUS_ORDER = tuple(sorted(_TERMINAL_FOR_STATUS))
_TERMINAL_PLACEHOLDERS = ", ".join("?" * len(_TERMINAL_FOR_STATUS_ORDER))

#: Meta's four statuses as a total order. Out-of-order arrival is ordinary, and
#: comparing rank is what makes a `delivered` landing after a `read` a no-op
#: rather than a regression. There is no stored event timestamp to compare as
#: well: `sent_whatsapp` has no column for one, and over a total order of four
#: values rank answers the question the timestamp would.
_STATUS_RANK = {
    "pending": 0, "accepted": 1, "sent": 2, "delivered": 3, "read": 4,
}

_TASK_LOG_MESSAGES = {
    "accepted": "WhatsApp message accepted by Meta",
    "sent": "WhatsApp message sent",
    "delivered": "WhatsApp message delivered",
    "read": "WhatsApp message read",
    "failed": "WhatsApp delivery failed",
    "window_closed": "WhatsApp delivery blocked: service window closed",
    "budget_exhausted": "WhatsApp delivery blocked: monthly attempt cap reached",
    "billing_blocked": "WhatsApp delivery blocked: billable circuit open",
    "opted_out": "WhatsApp delivery blocked: recipient opted out",
    "number_held": "WhatsApp delivery blocked: number on hold",
    "unconfigured": "WhatsApp delivery unconfigured",
    "unknown": "WhatsApp delivery unknown",
}

#: Every state that means a message reached nobody, and the words the alert
#: uses for it. `opted_out` is in the list on the spec's instruction rather
#: than by analogy — `## Design > Notifications` names the opt-out among the
#: five things that must alert: a confirmation prompt blocked here has to reach
#: the user some other way, or the task parks until `expire_stale_confirmations`
#: kills it two hours later. Deduplicated on the logical key, so it is one
#: alert per logical output rather than one per attempt.
_ALERT_LABELS = {
    "failed": "failed",
    "unknown": "delivery unknown",
    "window_closed": "blocked by a closed service window",
    "budget_exhausted": "blocked by the monthly attempt cap",
    "billing_blocked": "blocked by the billable circuit",
    "opted_out": "blocked by an opt-out",
    "number_held": "blocked by a hold on the number",
    "unconfigured": "unconfigured",
}


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

_FENCE_LINE = re.compile(r"\s*`{3,}.*")
_TABLE_RULE = re.compile(r"\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+")
_BLANK_RUN = re.compile(r"\n{3,}")
_SPACE_RUN = re.compile(r" {2,}")


def _sanitize(text: str) -> str:
    """The character-level pass every rendering shares.

    NUL and lone surrogates become U+FFFD rather than being dropped: a
    dropped character silently changes the text, and a lone surrogate cannot
    be encoded to UTF-8 at all, so leaving one in would make the send raise
    inside httpx and be recorded as ambiguous — a boundary error reported as a
    network one.
    """
    return "".join(
        "�" if ch == "\x00" or 0xD800 <= ord(ch) <= 0xDFFF else ch
        for ch in str(text)
    )


def _clean_markdown(text: str) -> str:
    """Markdown markers WhatsApp does not render, removed with nothing else.

    Fenced-code markers and table rules go and their text stays, per the spec.
    Heading markers go with them: they are the same kind of thing — a Markdown
    marker WhatsApp shows as a literal `#` — and the regex requires the space
    after the hashes, so `#1 priority` and `issue #42` are untouched.

    `**strong**` becomes `*bold*` and `__strong__` becomes `_italic_`, because
    WhatsApp's emphasis vocabulary is the single-character one and a doubled
    marker renders as a bold word wearing two stray asterisks. Single `*` and
    `_` survive untouched — that is the vocabulary, and stripping it the way
    the SMS renderer does would take formatting the recipient actually sees.
    Inline backticks go the way the fences do: the marker is not rendered, the
    text it wrapped is. None of this touches a URL, whose `__` is part of it.
    """
    lines: list[str] = []
    for line in text.splitlines():
        if _FENCE_LINE.fullmatch(line) or _TABLE_RULE.fullmatch(line):
            continue
        line = _HEADING.sub("", line)
        lines.append(outside_urls(line, _demarkdown_inline))
    return _BLANK_RUN.sub("\n\n", "\n".join(lines)).strip()


def _demarkdown_inline(text: str) -> str:
    return text.replace("**", "*").replace("__", "_").replace("`", "")


def _truncate(text: str, limit: int, suffix: str) -> str:
    """Cut to ``limit`` including ``suffix``, without splitting a grapheme.

    Python strings are code points, so an astral character is one index and
    cannot be halved — but a combining sequence can, and a cut that lands
    inside one leaves its marks stranded at the head of what was dropped and
    its base without them at the tail of what was kept. So the cut is walked
    back while the *first dropped* character is a combining mark, which lands
    it on that cluster's base and drops the cluster whole.

    **`combining()` is narrower than "grapheme".** It is zero for a
    zero-width joiner, a variation selector, a skin-tone modifier and a
    regional indicator, so an emoji sequence can still be cut in half — the
    halves render as separate emoji rather than as a replacement character, so
    the cost is cosmetic and bounded. Widening it means a real
    grapheme-cluster segmenter, which is a dependency for a cosmetic gain.

    A `limit` below the suffix's own length would otherwise return a string
    *longer* than the limit, which is the one thing both callers' contracts
    promise it does not; the suffix is cut too rather than dropped, so the
    reader still sees that something was removed.
    """
    if limit <= len(suffix):
        return suffix[:max(0, limit)]
    available = limit - len(suffix)
    cut = min(available, len(text))
    while 0 < cut < len(text) and unicodedata.combining(text[cut]) != 0:
        cut -= 1
    return text[:cut].rstrip() + suffix


def render_whatsapp(text: str, *, limit: int = WHATSAPP_TEXT_LIMIT) -> str:
    """One service message body, at most ``limit`` Unicode characters.

    The cap is applied here rather than by the generic splitter, and that is
    the reason `TransportCapabilities.max_message_length` is None for this
    surface: splitting one answer into three messages multiplies the October
    2026 per-message cost by three and gives the recipient three chances to
    read half an answer.
    """
    return render_whatsapp_result(text, limit=limit)[0]


def render_whatsapp_result(text: str, *, limit: int = WHATSAPP_TEXT_LIMIT) -> tuple[str, bool]:
    """Return the service body and whether any content was truncated."""
    cleaned = _clean_markdown(_sanitize(text))
    truncated = len(cleaned) > limit
    return (_truncate(cleaned, limit, TRUNCATION_SUFFIX) if truncated else cleaned), truncated


def _body_budget(
    caps: "WhatsAppProviderCaps | None", *, interactive: bool
) -> int:
    """How many characters one service message body may carry.

    The adapter's number, falling back to Meta's when there is no adapter to
    ask — which is only reachable on a path that then records `unconfigured`
    and sends nothing, so the fallback is about not crashing rather than about
    being right. Meta's is the conservative one of the two anyway.
    """
    if caps is None:
        return WHATSAPP_INTERACTIVE_BODY_LIMIT if interactive else WHATSAPP_TEXT_LIMIT
    return caps.interactive_body_limit if interactive else caps.service_body_limit


def confirmation_body_budget(config: Config) -> int:
    """What a confirmation question plus its answer sentence has to fit in.

    The scheduler's, and it is here rather than there so the arithmetic sits
    beside the gate that decides which kind of message actually carries the
    body. Three facts it folds together, none of which the scheduler should
    know: a confirmation carries quick-reply buttons, so it is sized against
    the **interactive** budget; a deployment with an approved proactive
    template may instead send the same body as a template parameter, whose cap
    is smaller again and is chosen inside the claim long after this; and a
    provider that supports no templates can never take that branch.

    The smaller budget is taken whenever both are possible, because it is the
    only one that cannot lose the tail sentence — which is the address
    `!confirm <id>` and a typed `YES` are answered at, and on a client that
    renders no buttons it is the only route left.

    Never raises: `active_adapter` answers `None` rather than raising, and
    `_body_budget` then falls back to Meta's numbers. A question sized to the
    conservative budget on a deployment whose adapter is broken is sent
    nowhere anyway.
    """
    caps = active_adapter(config)
    caps = caps.caps if caps is not None else None
    budget = _body_budget(caps, interactive=True)
    if (caps is None or caps.supports_templates) and template_available(config):
        budget = min(budget, TEMPLATE_PARAMETER_LIMIT)
    return budget


def render_template_parameter(
    text: str, *, limit: int = TEMPLATE_PARAMETER_LIMIT
) -> str:
    """One body parameter of an approved utility template.

    Stricter than a service message on one axis that is not aesthetic: Meta
    refuses a template parameter containing a newline, a tab or four or more
    consecutive spaces, so the whole value is flattened to single spaces.
    Control characters go for the same reason. The wording around the parameter
    is the operator's approved template, which istota never sees — hence the
    conservative cap.
    """
    return render_template_result(text, limit=limit)[0]


def render_template_result(text: str, *, limit: int = TEMPLATE_PARAMETER_LIMIT) -> tuple[str, bool]:
    """Return the flattened template body and an explicit truncation flag."""
    # Whitespace first, controls second, and the order matters: a tab is both,
    # and dropping it as a control would join the words either side of it.
    spaced = "".join(
        " " if ch.isspace() else ch for ch in _clean_markdown(_sanitize(text))
    )
    flattened = "".join(
        ch for ch in spaced
        if ch == " " or unicodedata.category(ch) not in ("Cc", "Cf")
    )
    flattened = _SPACE_RUN.sub(" ", flattened).strip()
    if len(flattened) <= limit:
        return flattened, False
    return _truncate(flattened, limit, TRUNCATION_SUFFIX.strip().replace("\n", " ")), True


# ---------------------------------------------------------------------------
# The customer service window
# ---------------------------------------------------------------------------


def _parse_sql_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.strptime(value.strip(), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc)


def service_window_open(binding, *, now: datetime | None = None) -> bool:
    """Whether a free-form service message is allowed to this binding now.

    Local state only, and deliberately conservative: Meta remains authoritative
    and may refuse a send this allowed. The opposite direction is the one that
    costs — a send istota believed was inside the window and Meta priced as a
    template is a charge on a deployment configured not to make any.

    A binding that has never written in has no window at all. That is not the
    same as a closed one in meaning, but it is the same answer, and inventing a
    window from `enrolled_at` would open one for a person who has never
    consented to be messaged.
    """
    if binding is None:
        return False
    opened = _parse_sql_datetime(getattr(binding, "last_user_message_at", None))
    if opened is None:
        return False
    return (now or datetime.now(timezone.utc)) < opened + SERVICE_WINDOW


def _destination(binding, caps: "WhatsAppProviderCaps | None") -> str:
    """Where a message to this binding goes, resolved at the last moment.

    **The adapter decides which column that is.** This used to return
    ``send_id or bootstrap_phone_number`` for every provider, which is Meta's
    answer written as though it were WhatsApp's: a Baileys row is latched by
    JID and carries no `send_id` at all, so the fallback fired and the send
    resolved to a bare E.164 number the socket cannot address. `address_field`
    names the column and `identity.address_for_binding` owns the two
    spellings, including how a configured bootstrap number is rendered into
    each.

    `caps is None` means no adapter could be built, and the answer is then
    whatever identity the row holds — the existence question, never a
    destination. `_gate` returns `unconfigured` before it reaches this on that
    path, so the only reader is `current_destination` answering
    `WhatsAppTransport.resolve_target`; see `identity.any_identity`.
    """
    from .identity import address_for_binding, any_identity  # noqa: PLC0415

    if binding is None:
        return ""
    if caps is None:
        return any_identity(binding)
    return address_for_binding(binding, caps.address_field)


# ---------------------------------------------------------------------------
# The WABA month and the local attempt cap
# ---------------------------------------------------------------------------


def quota_month(config: Config, *, now: datetime | None = None) -> str:
    """The WABA calendar month a claim counts against, as ``YYYY-MM``.

    Meta's announced allowance is per business phone number and per calendar
    month **on the business account**, which is why the zone is configured
    rather than assumed. A WABA at UTC+14 turns over fourteen hours before the
    daemon's own clock does, so counting in UTC would hand back a fresh
    allowance early there and keep spending an exhausted one at UTC-11.

    Never raises. `load_config` refuses an unresolvable zone, so the only way
    to reach the fallback is a daemon whose tzdata differs from the one that
    validated the file — and this is called from inside the claim transaction,
    where an exception would abort a send rather than bound it. UTC is the
    fallback because it is the zone the stored timestamps are already in.
    """
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError  # noqa: PLC0415

    moment = now or datetime.now(timezone.utc)
    try:
        zone = ZoneInfo(config.whatsapp.cloud.business_timezone or "UTC")
    except (ZoneInfoNotFoundError, ValueError, OSError):
        logger.warning(
            "whatsapp.quota.timezone_unresolved: counting the month in UTC",
        )
        zone = timezone.utc
    return moment.astimezone(zone).strftime("%Y-%m")


def attempt_limit(config: Config) -> int:
    """The service-attempt ceiling for this month, or ``0`` for unlimited.

    ``0`` means opposite things under the two policies, and picking the wrong
    one costs money in exactly the mode that exists to avoid it. Under
    ``allow_paid`` it is the operator saying "no local bound"; under
    ``free_guard`` it must never be read that way, so the value is clamped
    into the range `load_config` already enforces. The clamp is defence in
    depth against a `WhatsAppConfig` built in code rather than parsed.

    **A negative is clamped rather than read as unlimited, under both
    policies.** `load_config` refuses one either way, so this is the same
    defence in depth — but `max(0, limit)` would have resolved it to the
    *unbounded* reading in the paid mode, which is the one direction this
    function's whole argument says not to guess.
    """
    limit = config.whatsapp.cloud.monthly_service_attempt_limit
    if config.whatsapp.cloud.billing_policy == "allow_paid":
        return max(0, limit) if limit >= 0 else 1
    return min(max(limit, 1), WHATSAPP_FREE_GUARD_MAX_ATTEMPTS)


def service_attempts_used(conn, month: str) -> int:
    """Claimed service rows in ``month``. The count the cap is applied to.

    **Claims, not deliveries.** An attempt that failed may still have been
    counted by Meta and an ambiguous one may have arrived, so handing either
    slot back would make the bound overshoot by exactly the population a
    deployment in trouble has most of. A row blocked locally never reached
    Meta and has no `claimed_at`, so it is not counted and consumes nothing.
    """
    return conn.execute(
        "SELECT COUNT(*) FROM sent_whatsapp WHERE send_kind = 'service' "
        "AND quota_month = ? AND claimed_at IS NOT NULL",
        (month,),
    ).fetchone()[0]


def _service_budget_exhausted(conn, config: Config, month: str) -> bool:
    limit = attempt_limit(config)
    return bool(limit) and service_attempts_used(conn, month) >= limit


def template_available(config: Config) -> bool:
    """Whether a closed window has a paid template to fall through to.

    The policy is re-checked here and not merely at config load. `load_config`
    refuses ``proactive_template.enabled`` under ``free_guard``, but one
    validator standing between a free-biased deployment and a paid message is
    one place for the rule to be edited out of — and the whole point of
    ``free_guard`` is that no code path can spend money.
    """
    template = config.whatsapp.cloud.proactive_template
    return bool(
        config.whatsapp.cloud.billing_policy == "allow_paid"
        and template.enabled
        and template.name.strip()
        and template.language.strip()
    )


# ---------------------------------------------------------------------------
# The ledger
# ---------------------------------------------------------------------------


def _record(row) -> WhatsAppDeliveryRecord:
    return WhatsAppDeliveryRecord(
        logical_key=row["logical_key"],
        status=row["status"],
        send_kind=row["send_kind"],
        meta_message_id=row["meta_message_id"],
        error_code=row["error_code"],
        body_chars=row["body_chars"] or 0,
    )


def _gate(
    conn, config: Config, user_id: str, *, ignore_opt_out: bool, month: str,
    caps: "WhatsAppProviderCaps | None", ignore_hold: bool = False,
) -> tuple[str, str]:
    """``(status, send_kind)``: the state that blocks this send, or ``pending``.

    Ordered by whose decision it is. A disabled or invalid transport is the
    deployment's; a missing binding is the operator's; an opt-out is the
    *user's* and outranks everything below it, because reporting a closed
    window about somebody who asked not to be messaged is an operator alert
    nobody should be woken by. The billing circuit is next, then the window —
    which is the one of these a later message from the user reopens on its own
    — and the monthly cap last, because it is the only one that depends on
    which kind of message the window just chose.

    The kind is decided here rather than by the caller, and it has to be: the
    window read and the budget count both belong inside the claim's own
    transaction, and the kind is what says which of the two rendered bodies
    goes on the row.

    **Three of the six gates are the provider's rules rather than WhatsApp's,
    and each reads the capability that names its own precondition.** The
    billing circuit and the monthly cap are `metered`, the window is
    `has_service_window`, and the template fall-through is `supports_templates`.
    A provider with none of them reaches `pending` by the order above running
    unchanged and skipping the questions that cannot arise — which is the point
    of the record, and the reason this is not `if provider == …` scattered down
    the page. Every capability is True for Meta's Cloud API, so the order and
    the answers here are exactly what they were before the seam.

    `caps is None` is "there is no adapter to send through", which the caller
    resolves and cannot report any other way. It is `unconfigured` for the same
    reason a missing credential is: the deployment cannot reach the surface,
    and nothing was sent.
    """
    from ...config import whatsapp_config_errors

    if not config.whatsapp.enabled or whatsapp_config_errors(config):
        return "unconfigured", "service"
    if caps is None:
        return "unconfigured", "service"
    binding = db.get_whatsapp_binding(conn, user_id)
    if binding is None or not _destination(binding, caps):
        return "unconfigured", "service"
    if binding.opted_out_at is not None and not ignore_opt_out:
        return "opted_out", "service"
    held = binding.held_at is not None
    if held and not ignore_hold:
        return "number_held", "service"
    if (
        caps.metered
        and config.whatsapp.cloud.billing_policy == "free_guard"
        and db.whatsapp_billing_block(conn) is not None
    ):
        return "billing_blocked", "service"
    send_kind = "service"
    # The reply to a held number answers a message received a moment ago, which
    # the hold keeps off the binding's own window.
    if caps.has_service_window and not held and not service_window_open(binding):
        # A template is the only way past a closed window, and `free_guard`
        # forbids one outright — even inside the window — so a free-biased
        # deployment has nothing to fall through to. A provider that supports
        # no templates has nothing to fall through to either, and the two
        # conditions are kept apart rather than folded into
        # `template_available`: that one answers about the operator's config,
        # and this one about what the provider can express at all.
        if not caps.supports_templates or not template_available(config):
            return "window_closed", "service"
        send_kind = "template"
    if caps.metered and send_kind == "service" and _service_budget_exhausted(
        conn, config, month
    ):
        # Named for service attempts and counting only those. A template is
        # reachable only under `allow_paid`, which is the operator's explicit
        # acceptance of billing, so this number does not bound it. Pinned by
        # `test_a_template_attempt_does_not_consume_the_service_cap`, and the
        # setup guide has to say so where an operator sets the number.
        return "budget_exhausted", "service"
    return "pending", send_kind


def _group_gate(
    conn, config: Config, caps: "WhatsAppProviderCaps | None", room_token: str,
    logical_key: str,
) -> tuple[str, str]:
    """`_gate` for a send into a WhatsApp group room (multiplayer D6).

    No user binding and no opt-out: the destination is the group, which a
    member's STOP to their own chat with the bot does not govern. Groups are
    Baileys only, so an adapter that meters or keeps a service window — Meta's
    — has nothing to send through; the group must still be a registered,
    unarchived room bound to a group JID, or what is left of one deleted while
    the bot was off in it, for the answer to `!<bot> on|off` (#1403).
    """
    from ...config import whatsapp_config_errors
    from ...rooms.veto import NOTICE_REFERENCE
    from .groups import group_destination

    if not config.whatsapp.enabled or whatsapp_config_errors(config):
        return "unconfigured", "service"
    if caps is None or caps.metered or caps.has_service_window:
        return "unconfigured", "service"
    if not group_destination(
        conn, room_token, after_delete=logical_key.startswith(NOTICE_REFERENCE),
    ):
        return "unconfigured", "service"
    return "pending", "service"


def _group_destination_now(config: Config, room_token: str, logical_key: str) -> str:
    from ...rooms.veto import NOTICE_REFERENCE
    from .groups import group_destination

    with db.get_db(config.db_path) as conn:
        return group_destination(
            conn, room_token, after_delete=logical_key.startswith(NOTICE_REFERENCE),
        )


def _claim(
    config: Config,
    *,
    logical_key: str,
    user_id: str,
    task_id: int | None,
    bodies: dict[str, str],
    ignore_opt_out: bool,
    caps: "WhatsAppProviderCaps | None",
    ignore_hold: bool = False,
    request_id: str | None = None,
    relay_return_id: str | None = None,
    group_room: str | None = None,
) -> tuple[str, WhatsAppDeliveryRecord]:
    """Insert-or-reuse one ledger row and take it, in one transaction.

    Returns ``(outcome, record)`` where outcome is `claimed`, `blocked` or
    `settled`. `settled` means the row already exists in a state no automatic
    path may leave — a completed send, a local refusal, or a row another worker
    has claimed and not yet finished.

    `BEGIN IMMEDIATE` around the read and the write together is what makes the
    concurrent case safe: without it two workers both read "no row" and the
    second's INSERT raises on the unique index, which is recoverable, but two
    workers both reading an unclaimed `pending` and both updating it is not.
    **The monthly reservation rides on that same lock**, which is the whole of
    why the cap is concurrency-safe: the count and the row that increments it
    are one write transaction, so the final slot cannot be read as free twice.

    The UPDATE branch is reachable only for a row this function did not write.
    Every row it writes is either `pending` with a claim stamped or a blocked
    status, and both are caught by the early return above — so what reaches the
    UPDATE is an unclaimed `pending` row from somewhere else: a future producer,
    a hand-written repair, a restored snapshot. It is exercised by
    `test_an_unclaimed_pending_row_is_claimable`, and the reason to keep it is
    that the alternative is an INSERT raising on `logical_key`'s unique index.

    `bodies` carries both renderings because the gate is what picks between
    them. `quota_month` is stamped on every row, blocked ones included — it
    records which month the decision was made in — and only a *claimed* row
    counts against the allowance.
    """
    now = db.sql_datetime_now()
    month = quota_month(config)
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM sent_whatsapp WHERE logical_key = ?", (logical_key,),
        ).fetchone()
        if row is not None and (
            row["status"] in _NO_RESEND or row["claimed_at"] is not None
        ):
            return "settled", _record(row)
        if group_room is not None:
            status, send_kind = _group_gate(
                conn, config, caps, group_room, logical_key,
            )
        else:
            status, send_kind = _gate(
                conn, config, user_id, ignore_opt_out=ignore_opt_out, month=month,
                caps=caps, ignore_hold=ignore_hold,
            )
        if request_id is not None:
            from istota.relay.requests import admit_request

            bodies.update(admit_request(
                conn, config, request_id=request_id, user_id=user_id,
                logical_key=logical_key, send_kind=send_kind, status=status,
                ignore_opt_out=ignore_opt_out,
            ))
        if relay_return_id is not None:
            from istota.relay.relays import return_payload
            from istota.relay.requests import RequestError

            if logical_key != "relay-return:" + relay_return_id or send_kind != "service":
                raise RequestError("return_template_unavailable")
            _, body = return_payload(conn, config, relay_id=relay_return_id, actor_user_id=user_id, surface="whatsapp")
            bodies.update(service=body, template=body)
        body = bodies[send_kind]
        digest = hashlib.sha256(body.encode()).hexdigest()
        claimed_at = now if status == "pending" else None
        if row is None:
            conn.execute(
                "INSERT INTO sent_whatsapp (logical_key, user_id, task_id, "
                "send_kind, status, body_chars, body_sha256, quota_month, "
                "claimed_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    logical_key, user_id, task_id, send_kind, status, len(body),
                    digest, month, claimed_at, now, now,
                ),
            )
        else:
            conn.execute(
                "UPDATE sent_whatsapp SET send_kind = ?, status = ?, "
                "body_chars = ?, body_sha256 = ?, task_id = COALESCE(?, task_id), "
                "quota_month = ?, claimed_at = ?, updated_at = ? "
                "WHERE logical_key = ?",
                (
                    send_kind, status, len(body), digest, task_id, month,
                    claimed_at, now, logical_key,
                ),
            )
        fresh = conn.execute(
            "SELECT * FROM sent_whatsapp WHERE logical_key = ?", (logical_key,),
        ).fetchone()
        record = _record(fresh)
        if status != "pending":
            # The row's task id, not the caller's. The UPDATE above is
            # `COALESCE(?, task_id)`, so a pre-existing row keeps its own when
            # the caller passes None — and `db.log_task` on None writes
            # nothing, so the blocked state would never reach that task's log.
            _log_transition(conn, record, fresh["task_id"])
    return ("claimed" if status == "pending" else "blocked"), record


def _stamp_attempt(config: Config, logical_key: str) -> None:
    now = db.sql_datetime_now()
    with db.get_db(config.db_path) as conn:
        conn.execute(
            "UPDATE sent_whatsapp SET attempted_at = ?, updated_at = ? "
            "WHERE logical_key = ?",
            (now, now, logical_key),
        )


def _settle(
    config: Config,
    logical_key: str,
    status: str,
    *,
    meta_message_id: str | None = None,
    error_code: str | None = None,
) -> WhatsAppDeliveryRecord:
    """Write one row's outcome. One transaction, one row, nothing else.

    **Refuses a row that is already terminal**, which is the one-send contract
    stated where the write happens rather than only where the claim is. Every
    ordinary settle lands on a `pending` row and never meets the guard; what it
    covers is a second settle for one logical key, which `deliver_whatsapp`'s
    escape wrapper can reach when a cancellation arrives after the first has
    committed. Without it that wrapper overwrites a settled row with `unknown`
    — the one state an operator can never resolve — and since ISSUE-490 the row
    it would overwrite may be a `failed` Meta reported definitively, error code
    and all.

    Deliberately does **not** drain the statuses parked for this id: that is
    `_settle_async`, in its own transaction afterwards. Draining in here was
    written first and is wrong in a way worth recording, because the ordering
    argument for it is sound and the failure mode is not. `db.get_db` commits
    only on a clean exit, so any raise out of a replay — a notification write,
    the admin file `_write_billing_alerts` reads, a missing parked table —
    unwinds the `meta_message_id` write with it. That loses the id of a message
    Meta accepted, no later status can ever match the row again, and the escape
    wrapper then settles it `unknown`: strictly worse than the bug being fixed.
    """
    now = db.sql_datetime_now()
    with db.get_db(config.db_path) as conn:
        try:
            changed = conn.execute(
                "UPDATE sent_whatsapp SET status = ?, "
                "meta_message_id = COALESCE(?, meta_message_id), "
                "error_code = COALESCE(?, error_code), updated_at = ? "
                f"WHERE logical_key = ? AND status NOT IN ({_TERMINAL_PLACEHOLDERS})",
                (status, meta_message_id, error_code, now, logical_key,
                 *_TERMINAL_FOR_STATUS_ORDER),
            ).rowcount
        except sqlite3.IntegrityError:
            # `meta_message_id` is unique. Meta returning an id already on
            # another row is not something a resend could have caused — nothing
            # here resends — so it is a Meta or a clock anomaly, and the honest
            # record is that we do not know what happened to this one.
            #
            # The accepted id is lost from the row, which is the cost of the
            # unique index and is why it is fingerprinted into the log instead:
            # a message Meta took and billed for would otherwise be traceable
            # from nowhere, and no later status callback can match it either.
            logger.warning(
                "whatsapp.outbound.unknown reason=duplicate_message_id message=%s",
                message_fingerprint(meta_message_id),
            )
            # Its own rowcount, because the guarded UPDATE above raised rather
            # than returning one. Reaching this branch already proves the row
            # was not terminal — a WHERE that matches nothing writes nothing
            # and so can violate no constraint — but the count is what the
            # transition log reads and it has to come from the write that
            # happened.
            changed = conn.execute(
                "UPDATE sent_whatsapp SET status = 'unknown', updated_at = ? "
                "WHERE logical_key = ?",
                (now, logical_key),
            ).rowcount
        row = conn.execute(
            "SELECT * FROM sent_whatsapp WHERE logical_key = ?", (logical_key,),
        ).fetchone()
        record = _record(row)
        if changed:
            _log_transition(conn, record, row["task_id"])
        else:
            # Not a transition, so not a transition log line: the row is what
            # it already was, and saying otherwise would put a state it never
            # entered into the task log.
            logger.info(
                "whatsapp.outbound.settle_refused status=%s current=%s message=%s",
                status, record.status,
                message_fingerprint(record.meta_message_id),
            )
    return record


def _log_transition(conn, record: WhatsAppDeliveryRecord, task_id) -> None:
    message = _TASK_LOG_MESSAGES.get(record.status)
    if task_id is not None and message is not None:
        db.log_task(
            conn, task_id,
            "error" if record.status in ("failed", "unknown") else "info",
            message,
        )
    logger.info(
        "whatsapp.outbound.%s task_id=%s message=%s error_code=%s",
        record.status, task_id, message_fingerprint(record.meta_message_id),
        record.error_code,
    )


# ---------------------------------------------------------------------------
# Failure alerts
# ---------------------------------------------------------------------------


def _write_failure_alert(conn, record: WhatsAppDeliveryRecord, user_id, task_id):
    """One durable alert row about a WhatsApp send that reached nobody.

    The row itself is `transport._alerts.write_delivery_failure`, shared with
    the SMS surface for the reason that module's docstring gives — the two
    were the same sentence, the same `task #N` fallback and the same hashed
    dedup key on both sides, and only the label table genuinely differs.
    Deduplicated on the logical key, so a repeated attempt at one logical
    output bumps a row rather than raising a push per try; the caller pushes
    it after its transaction closes.
    """
    from .._alerts import write_delivery_failure

    return write_delivery_failure(
        conn,
        surface_label="WhatsApp",
        dedup_prefix="whatsapp",
        user_id=user_id,
        task_id=task_id,
        logical_key=record.logical_key,
        status=record.status,
        labels=_ALERT_LABELS,
    )


def _alert_failure(
    config: Config, record: WhatsAppDeliveryRecord, user_id: str, task_id
) -> None:
    """Write and push the failure alert, with WhatsApp taken out of the route.

    Sync, and never raises: the caller is on a delivery path whose own contract
    is that a failed alert does not become a failed send. Reporting a WhatsApp
    failure over WhatsApp would be a notice addressed to exactly the person who
    has just been shown to be unreachable, and on a metered surface a second
    billed message chasing a first that failed.
    """
    from .._alerts import push_off_surface

    try:
        with db.get_db(config.db_path) as conn:
            raised = _write_failure_alert(conn, record, user_id, task_id)
        push_off_surface(
            config, raised,
            exclude_surface="whatsapp", reference_prefix="whatsapp-failure",
        )
    except Exception:
        logger.warning("whatsapp.outbound.alert_failed", exc_info=True)


def _push_drained_alerts(config: Config, alerts: tuple[object, ...]) -> None:
    """Push the alerts a replayed status owed, once the settle has committed.

    The webhook's own `deliver_pending_alerts` does exactly this for a status
    that arrived in time; this is the same call for one that did not, and it
    takes the same `whatsapp-alert` prefix so the two cannot be told apart by
    the reference id — the alert is the same alert, and only the path it took
    to get here differs. Off-surface for the reason every alert on this module
    is: the notice is about WhatsApp failing, or about it costing money, and
    both are addressed to somebody the surface has just shown it should not be
    used to reach.

    Sync and never raises, like `_alert_failure` beside it: the caller is on a
    delivery path whose contract is that a failed alert is not a failed send.
    `push_off_surface` documents itself as never raising, so the guard is for
    what happens if that ever stops being true rather than for a path reachable
    today — a raise from here lands in `deliver_whatsapp`'s escape wrapper,
    which would settle an already-accepted row `unknown`. Per alert, so one
    that cannot be pushed does not take the rest of the batch with it.
    """
    from .._alerts import push_off_surface

    for alert in alerts:
        try:
            push_off_surface(
                config, alert,
                exclude_surface="whatsapp", reference_prefix="whatsapp-alert",
            )
        except Exception:
            logger.warning("whatsapp.outbound.alert_failed", exc_info=True)


async def _settle_async(
    config: Config, logical_key: str, status: str, **fields,
) -> WhatsAppDeliveryRecord:
    """Settle one row, then replay whatever was waiting on the id it wrote.

    Two transactions, in this order, and the order is the whole of it. The
    settle commits on its own, so no failure in the replay can unwind the id
    write; the replay then runs against a row that already holds the id, which
    is what lets it go through `apply_delivery_event` unchanged.

    **Nothing between the two can lose a status.** A status is parked only
    under `handle_whatsapp_batch`'s `BEGIN IMMEDIATE`, which holds the write
    lock across its own row lookup and the park, and the settle's UPDATE needs
    that same lock — so a batch either commits its park before the settle
    (this call drains it) or does its lookup after (it finds the row and
    applies the status directly). There is no interleaving that parks a status
    the drain has already run past.

    Every settle goes through here rather than only the accepted one, because
    `_drain_parked_statuses` keys on the id the *row* holds and the escape
    wrapper in `deliver_whatsapp` can reach a row an earlier settle already
    gave an id to. The replay is never allowed to raise: a billable status
    tripping the circuit is a database write that has already committed, and
    failing the send over the notice about it helps nobody.
    """
    record = await asyncio.to_thread(
        _settle, config, logical_key, status, **fields,
    )
    if not record.meta_message_id:
        return record
    try:
        drained, alerts = await asyncio.to_thread(
            _drain_parked_statuses, config, record.meta_message_id,
        )
    except Exception:
        logger.warning("whatsapp.outbound.drain_failed", exc_info=True)
        return record
    if alerts:
        await asyncio.to_thread(_push_drained_alerts, config, alerts)
    return drained if drained is not None else record


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------


#: Provider faults already reported at WARNING, as ``<provider>:<ExcType>``.
#: Process-lifetime and deliberately unbounded in the only axis that matters:
#: both keys come from code — the provider name is refused at config load
#: unless it is one of two, and the type is whatever the import raised — so
#: there is no caller-chosen value here to grow it.
_REPORTED_PROVIDER_FAULTS: set[str] = set()


def active_adapter(config: Config) -> "WhatsAppProviderAdapter | None":
    """The adapter this deployment sends through, or ``None``.

    **Never raises**, and that is the whole reason it is a function rather than
    two lines at each call site. `make_provider_registry` raises on a provider
    name it does not know, and `_load_builder` on a provider module that cannot
    be imported; both are config- or install-level faults, and both would
    otherwise escape from inside `deliver_whatsapp`'s claim-to-settle region,
    where the wrapper there settles the row `unknown` — the one state an
    operator can never resolve — for a send that provably never happened. So a
    failure is `None`, which every caller reads as `unconfigured`: the
    fail-closed direction, and the same answer a missing credential already
    gets.

    No database and no client, which is what makes it safe to call on the
    event loop as both callers do: the registry's builders construct closures,
    and the Cloud adapter's session is made and closed inside one `send`. A
    *successful* import is cached in `sys.modules`; a failing one is not, so on
    a deployment naming a provider whose module is absent every call repeats
    the finder walk and raises. That is the shape the report below is bounded
    for, and it is reachable today: `WHATSAPP_PROVIDER_NAMES` carries `baileys`
    and the config load accepts it, while `providers/baileys.py` does not exist
    yet.

    **The failure is reported once per process and per reason.** Both callers
    are hot — `is_whatsapp_configured` runs on the notification routing path
    and in `doctor` — so an unbounded `exc_info` here writes a traceback per
    notification for the life of the daemon, into the rotating log the admin
    Logs pane reads back line by line. The first one carries the traceback
    because an operator has to see the cause; the rest are debug. Keyed on the
    provider and the exception type rather than counted, so a *different*
    failure on the same provider is still reported.
    """
    try:
        from .providers.registry import make_provider_registry  # noqa: PLC0415

        return make_provider_registry(config).active()
    except Exception as exc:
        reason = f"{config.whatsapp.provider}:{type(exc).__name__}"
        if reason in _REPORTED_PROVIDER_FAULTS:
            logger.debug(
                "whatsapp.outbound.provider_unavailable reason=%s", reason,
            )
        else:
            _REPORTED_PROVIDER_FAULTS.add(reason)
            logger.warning(
                "whatsapp.outbound.provider_unavailable reason=%s: every "
                "WhatsApp send is recorded `unconfigured` until this resolves",
                reason, exc_info=True,
            )
        return None


async def deliver_whatsapp(
    config: Config,
    *,
    logical_key: str,
    user_id: str,
    text: str,
    task_id: int | None = None,
    buttons: tuple[tuple[str, str], ...] = (),
    reply_to_message_id: str | None = None,
    ignore_opt_out: bool = False,
    ignore_hold: bool = False,
    client=None,
    request_id: str | None = None,
    relay_return_id: str | None = None,
    group_room: str | None = None,
    attach_media: bool = False,
    generated_image: bytes | None = None,
) -> WhatsAppDeliveryRecord:
    """Claim and perform one logical send. At most one Cloud API call.

    `attach_media` lets the first `/chat/files` image embedded in the text go
    out as a native image, staged from `user_id`'s workspace (ISSUE-639). Only
    a caller that knows the text answers `user_id`'s own turn may pass it:
    the transport for a task's result, the drain for a self-send. Without it,
    and wherever the adapter cannot send media, every embed is replaced by its
    alt text, since a relative URL is not a link on a phone. Either way it is
    still one claim and one provider call.

    `generated_image` is a picture the daemon made for this text (a location
    share's map, which shows what the text's own map link already discloses),
    sent with the text as its caption wherever the adapter can send media.
    It needs no `attach_media`, since it is nobody's workspace file, and it
    takes the one image slot ahead of an embed, which then goes as alt text.
    The returned record's `media_staged` says whether it rode the request.

    `group_room` sends into the WhatsApp group that room is bound to rather
    than to `user_id`'s own chat; `user_id` is then who the ledger row and any
    failure alert belong to.

    `client` is the Cloud client injection this function has always taken, and
    it is now applied by replacing the resolved adapter's `send` rather than by
    a branch further down. Same semantics — the caller's client is used and is
    not closed — and it keeps `_send_claimed` with one send path instead of
    two. With no adapter resolved there is nothing to send through and the gate
    records `unconfigured` before the client is ever reached, which is what a
    misconfigured deployment already did.

    `ignore_opt_out` has exactly one caller and must keep exactly one: the
    acknowledgement of a STOP, which the spec makes a single best-effort
    message *after* the opt-out is stored. Anything else passing it would
    make the opt-out advisory. `ignore_hold` is the same kind of flag for a
    number on hold (`holds`): only the hold's own reply passes it.

    Every database step is synchronous SQLite and runs on a worker thread. Two
    callers submit this to the process-global runtime loop through `run_coro`
    — the loop the Talk poller runs on — so opening a connection inline would
    wait on the WAL write lock from inside the loop thread and stall the whole
    runtime until the busy timeout expired.

    **Nothing may escape between the claim and the settle.** The claim commits
    `claimed_at`, and from that instant every later call for this logical key
    reads the row as settled and returns without sending — so a raise in
    between leaves a row that is never sent, never settled and never alerted,
    with the answer lost and nothing saying so. `_send_claimed` is therefore
    wrapped whole, and an escape lands on `unknown` for the same reason a
    timeout does: past `_stamp_attempt` the request may have gone out, and
    from out here there is no way to tell which side of it the failure fell.
    """
    # Resolved before the bodies, because the body budget is now the adapter's
    # answer rather than a constant. `active_adapter` never raises and does no
    # I/O, so moving it above costs nothing and the ordering is what stops a
    # Baileys send being rendered against Meta's interactive cap.
    adapter = active_adapter(config)
    if adapter is not None and client is not None:
        adapter = replace(adapter, send=client.send)
    caps = adapter.caps if adapter is not None else None
    may_attach = bool(
        attach_media and caps is not None and caps.outbound_media and not buttons
    )
    may_attach_generated = bool(
        generated_image and caps is not None and caps.outbound_media and not buttons
    )
    media_plan: tuple[str, str] | None = None
    if request_id is None:
        from .outbound_media import split_image  # noqa: PLC0415

        split = split_image(text)
        text = split.with_alt
        if may_attach and split.path and not may_attach_generated:
            media_plan = (
                split.path,
                render_whatsapp(split.without, limit=_body_budget(caps, interactive=False)),
            )
    # Both renderings, because only the claim's own transaction can read the
    # service window and therefore decide which one this send is. Both are
    # pure functions of `text`, so computing the unused one costs two regex
    # passes and buys the kind decision staying where the lock is.
    bodies = {} if request_id is not None else {
        "service": render_whatsapp(
            text,
            # A message carrying buttons is a different object on Meta's API
            # with a quarter of the plain-text body limit, and rendering it at
            # 4096 means Meta refuses every confirmation question longer than
            # 1024 — a definite failure, so the question is asked nowhere. A
            # provider with no interactive object declares the two budgets
            # equal and loses nothing. With no adapter the numbers are unused:
            # the gate below records `unconfigured` and nothing is sent.
            limit=_body_budget(caps, interactive=bool(buttons)),
        ),
        "template": render_template_parameter(text),
    }
    outcome, record = await asyncio.to_thread(
        _claim, config,
        logical_key=logical_key, user_id=user_id, task_id=task_id,
        bodies=bodies, ignore_opt_out=ignore_opt_out, caps=caps,
        ignore_hold=ignore_hold, request_id=request_id, relay_return_id=relay_return_id,
        group_room=group_room,
    )
    if outcome == "settled":
        return record
    if outcome == "blocked":
        await asyncio.to_thread(_alert_failure, config, record, user_id, task_id)
        return record

    body = bodies[record.send_kind]
    if request_id is not None and attach_media:
        # A self-send's body was rendered and hashed when it was queued, so
        # the embed is read out of the admitted rendering rather than the text.
        from .outbound_media import split_image  # noqa: PLC0415

        split = split_image(body)
        body = split.with_alt
        if may_attach and split.path and not may_attach_generated:
            media_plan = (split.path, split.without)
    generated = generated_image if may_attach_generated else None
    if record.send_kind != "service":
        media_plan = None
        generated = None
    try:
        return await _send_claimed(
            config, logical_key=logical_key, user_id=user_id,
            body=body, send_kind=record.send_kind, media_plan=media_plan,
            generated_image=generated,
            task_id=task_id, buttons=buttons,
            reply_to_message_id=reply_to_message_id, adapter=adapter, request_id=request_id, relay_return_id=relay_return_id,
            group_room=group_room, ignore_hold=ignore_hold,
        )
    except BaseException:
        # `BaseException`, not `Exception`: this runs as a FastAPI background
        # task and inside `run_coro`, so a shutdown delivers `CancelledError`
        # — which would otherwise leave exactly the stuck claimed row this
        # wrapper exists to prevent, on the one path where the send may
        # already be on the wire.
        logger.warning("whatsapp.outbound.unknown reason=deliver_escaped")
        try:
            record = await _settle_async(config, logical_key, "unknown")
            await asyncio.to_thread(
                _alert_failure, config, record, user_id, task_id,
            )
        except Exception:
            # The row could not be settled either. Nothing further to try; the
            # original failure is what matters and is re-raised below.
            logger.warning("whatsapp.outbound.settle_failed", exc_info=True)
        raise


async def _send_claimed(
    config: Config,
    *,
    logical_key: str,
    user_id: str,
    body: str,
    send_kind: str,
    task_id: int | None,
    buttons: tuple[tuple[str, str], ...],
    reply_to_message_id: str | None,
    adapter,
    request_id: str | None = None,
    relay_return_id: str | None = None,
    group_room: str | None = None,
    media_plan: tuple[str, str] | None = None,
    generated_image: bytes | None = None,
    ignore_hold: bool = False,
) -> WhatsAppDeliveryRecord:
    """The body of :func:`deliver_whatsapp` from a claimed row onwards.

    Split in two at the one line that matters: everything before
    `adapter.send` is provably a message that never left, and everything from
    it onwards may have. A failure in the first half settles **`failed`**, not
    `unknown` — `unknown` says the request may have reached the provider and is
    the one state an operator can never resolve, so spending it on a case whose
    answer is known makes the ledger less useful, not more careful.

    The client's construction moved into the adapter's own `send` with the rest
    of its lifetime, and the ledger outcome is unchanged by that: a client that
    cannot be built is a message that never left, so the Cloud adapter returns a
    *definite* failure and this function settles `failed` exactly where its
    pre-send arm used to.

    `media_plan` is ``(workspace path, caption)``. The image is staged in the
    pre-send half, and a refusal there is not a failure: the claimed `body`
    already carries the image's alt text and goes out alone. The staged copy
    is removed once the send has an answer, whatever the answer.
    `generated_image` is staged the same way, captioned with the whole body.
    """
    staged = None
    try:
        # Resolved *after* the claim and immediately before the call, so a
        # binding the operator changed while the task ran is honoured and the
        # old destination never receives the answer.
        if group_room is not None:
            destination = await asyncio.to_thread(
                _group_destination_now, config, group_room, logical_key,
            )
        elif relay_return_id is not None:
            from istota.relay.relays import return_whatsapp_destination

            destination = await asyncio.to_thread(return_whatsapp_destination, config, relay_id=relay_return_id,
                                                  actor_user_id=user_id, caps=adapter.caps)
        elif request_id is None:
            destination = await asyncio.to_thread(
                _send_destination, config, user_id, adapter.caps, ignore_hold,
            )
            if destination is None:
                record = await _settle_async(config, logical_key, "number_held")
                await asyncio.to_thread(_alert_failure, config, record, user_id, task_id)
                return record
        else:
            from istota.relay.requests import request_destination, RequestError

            try:
                destination = await asyncio.to_thread(
                    request_destination, config, request_id=request_id,
                    user_id=user_id, caps=adapter.caps,
                )
            except RequestError as exc:
                record = await _settle_async(config, logical_key, "failed", error_code=str(exc))
                await asyncio.to_thread(_alert_failure, config, record, user_id, task_id)
                return record
        if not destination:
            record = await _settle_async(config, logical_key, "unconfigured")
            await asyncio.to_thread(_alert_failure, config, record, user_id, task_id)
            return record
        if media_plan is not None:
            from .outbound_media import stage_image  # noqa: PLC0415

            staged = await asyncio.to_thread(
                stage_image, config, user_id, media_plan[0],
            )
            if staged is not None:
                staged = replace(staged, caption=media_plan[1])
        elif generated_image is not None:
            from .outbound_media import stage_image_bytes  # noqa: PLC0415

            staged = await asyncio.to_thread(stage_image_bytes, config, generated_image)
            if staged is not None:
                staged = replace(staged, caption=body)
        request = _request(config, destination, body, send_kind, buttons,
                           reply_to_message_id)
        if staged is not None:
            request = replace(request, media=staged)
        await asyncio.to_thread(_stamp_attempt, config, logical_key)
    except Exception:
        # Nothing has reached the network: the binding read, the request build
        # and the attempt stamp all run before the first byte. No
        # `exc_info` on the message itself would carry the body — a traceback
        # prints frames, not locals — so it is kept, since the cause here is
        # a database or a configuration fault an operator has to see.
        logger.warning(
            "whatsapp.outbound.failed reason=presend_error", exc_info=True,
        )
        await asyncio.to_thread(_discard_media, config, staged)
        record = await _settle_async(config, logical_key, "failed")
        await asyncio.to_thread(_alert_failure, config, record, user_id, task_id)
        return record

    try:
        result = await adapter.send(request)
    except Exception:
        # `adapter.send` has its own never-raises contract; this is the backstop
        # for a double that does not, and for anything the adapter's own
        # handler missed. From here the request may have gone out.
        logger.warning("whatsapp.outbound.unknown reason=send_raised")
        result = None
    finally:
        if staged is not None:
            await asyncio.to_thread(_discard_media, config, staged)

    if isinstance(result, WhatsAppSendResult):
        # The only branch that can drain: it is the one that writes the id the
        # parked statuses are waiting on. A status that beat the write may have
        # taken the row straight to `failed`, so `record` is what the row says
        # now rather than the `accepted` this branch asked for.
        record = await _settle_async(
            config, logical_key, "accepted", meta_message_id=result.message_id,
        )
        return replace(record, media_staged=staged is not None)
    definite = bool(getattr(result, "definite", False))
    record = await _settle_async(
        config, logical_key, "failed" if definite else "unknown",
        error_code=getattr(result, "error_code", None),
    )
    await asyncio.to_thread(_alert_failure, config, record, user_id, task_id)
    return replace(record, media_staged=staged is not None)


def _discard_media(config: Config, staged) -> None:
    if staged is None:
        return
    from .outbound_media import discard  # noqa: PLC0415

    discard(config, staged)


def _request(
    config: Config,
    destination: str,
    body: str,
    send_kind: str,
    buttons: tuple[tuple[str, str], ...],
    reply_to_message_id: str | None,
) -> WhatsAppSendRequest:
    """One Cloud API call described, for whichever kind the gate chose.

    A template carries **neither the buttons nor the reply id**, and both
    omissions are decisions. An approved template's buttons are Meta account
    state istota neither creates nor can map onto a confirmation id, so a
    question sent this way is answered by a typed `YES` or by `!confirm <id>`
    — which is why the scheduler keeps that sentence inside the smaller of the
    two budgets. And the message a reply id would point at is by definition
    more than twenty-four hours old, since a template is only reachable once
    the window has shut.
    """
    if send_kind == "template":
        template = config.whatsapp.cloud.proactive_template
        return WhatsAppSendRequest(
            to=destination, text=body, kind="template",
            template_name=template.name.strip(),
            template_language=template.language.strip(),
        )
    return WhatsAppSendRequest(
        to=destination, text=body, kind="service",
        reply_to_message_id=reply_to_message_id, buttons=tuple(buttons),
    )


def group_room_for_task(config: Config, task) -> str | None:
    """The WhatsApp group room a task answers into, or None for any other task.

    Only a task a group's own turn created (source `whatsapp`, its token a
    room bound to a group). A task from anywhere else — a web turn in the
    group's room included, which the group's own members never see — never
    reaches the group through here.
    """
    if task is None or task.source_type != "whatsapp" or not task.conversation_token:
        return None
    if not config.db_path or not Path(config.db_path).exists():
        return None
    from .groups import group_destination

    with db.get_db(config.db_path) as conn:
        if group_destination(conn, task.conversation_token):
            return task.conversation_token
    return None


def is_group_task(config: Config, task) -> bool:
    """Whether a WhatsApp task was a group's turn, deliverable now or not.

    The question `group_room_for_task` cannot answer by returning None: a
    group whose room was archived or unbound since the turn must not have its
    answer sent to the host's own chat instead.
    """
    if task is None or task.source_type != "whatsapp" or not task.conversation_token:
        return False
    if not config.db_path or not Path(config.db_path).exists():
        return False
    from . import whatsapp_conversation_token

    with db.get_db(config.db_path) as conn:
        room = db.get_room(conn, task.conversation_token)
        if room is None or room.origin != "whatsapp":
            return False
        binding = db.get_room_binding(conn, room.token, "whatsapp")
        # Only the task owner's exact private ref proves this is not a group.
        # An archived or unbound group must still refuse a private-chat fallback.
        private_ref = whatsapp_conversation_token(task.user_id)
        return binding is None or binding.surface_ref != private_ref


def current_destination(
    config: Config, user_id: str, caps: "WhatsAppProviderCaps | None" = None,
) -> str:
    """The user's WhatsApp destination right now, or ``""``.

    Public because two callers outside the send path ask the same question for
    a different reason: `WhatsAppTransport.resolve_target` needs to know
    whether a destination exists at all before the planner keeps the leg, and
    it must not learn what the destination *is* — the answer it returns is the
    conversation token.

    `caps` is **passed in** by `_send_claimed`, which is already holding the
    adapter it is about to send through, and omitted by `resolve_target`,
    which is asking the existence question and has no adapter in scope. It is
    deliberately not resolved here when absent: building a registry inside
    this function would put an import and a provider-module load behind a
    database read on the delivery planner's path, and the answer to the
    existence question does not need one.
    """
    with db.get_db(config.db_path) as conn:
        return _destination(db.get_whatsapp_binding(conn, user_id), caps)


def _send_destination(
    config: Config, user_id: str, caps: "WhatsAppProviderCaps", ignore_hold: bool,
) -> str | None:
    """`current_destination` for a claimed send, or None when the number went
    on hold after the claim. The hold's own reply goes to the account that wrote."""
    from .holds import contested_address  # noqa: PLC0415

    with db.get_db(config.db_path) as conn:
        binding = db.get_whatsapp_binding(conn, user_id)
    address = _destination(binding, caps)
    if binding is None or binding.held_at is None:
        return address
    return contested_address(binding, address) if ignore_hold else None


# ---------------------------------------------------------------------------
# Status callbacks
# ---------------------------------------------------------------------------


def _observe_pricing(
    conn, config: Config, row,
    event: WhatsAppDeliveryEvent | WhatsAppParkedStatus,
) -> tuple[object, ...]:
    """Store what Meta said this message cost, and trip the circuit if it did.

    Returns the buffered billing alerts, empty when the circuit did not
    open on this status.

    **Read, never derived.** The normalizer takes `pricing.billable` off the
    payload and refuses to infer it from anything else (PyWa's own
    `Pricing.from_dict` guesses it from `type == "regular"`), so `None` here
    means Meta said nothing — which is neither free nor paid, and is stored as
    NULL rather than resolved to either.

    **A `true` is never downgraded.** Two statuses about one message can
    disagree, and a row reading `free` beside a circuit the first of them
    opened would contradict the evidence an operator is being asked to take to
    Meta billing. Every other field takes the latest non-NULL observation.

    The circuit itself is `free_guard`'s alone: under `allow_paid` the operator
    has accepted billing and the pricing is recorded as an observation and
    nothing more.
    """
    updates: dict[str, object] = {}
    if event.billable is not None:
        updates["billable"] = 1 if (event.billable or row["billable"] == 1) else 0
    for column, value in (
        ("pricing_model", event.pricing_model),
        ("pricing_category", event.pricing_category),
        ("pricing_type", event.pricing_type),
    ):
        if value is not None:
            updates[column] = value
    if updates:
        # The column names are this function's own literals — the keys are set
        # four lines above from a fixed tuple — so the interpolation carries no
        # caller value; every observed value is a bound parameter.
        assignments = ", ".join(f"{column} = ?" for column in updates)
        conn.execute(
            f"UPDATE sent_whatsapp SET {assignments}, updated_at = ? WHERE id = ?",
            (*updates.values(), db.sql_datetime_now(), row["id"]),
        )
        logger.info(
            "whatsapp.delivery.priced message=%s billable=%s category=%s",
            message_fingerprint(event.message_id), event.billable,
            event.pricing_category,
        )

    if not event.billable or config.whatsapp.cloud.billing_policy != "free_guard":
        return ()
    if not db.block_whatsapp_billing(conn, event.message_id):
        # The circuit was already open. One alert per outage, not one per
        # status: every later billable message is the same operator decision.
        return ()
    logger.warning(
        "whatsapp.billing.blocked message=%s category=%s: every later WhatsApp "
        "send is refused until `istota whatsapp billing-unblock`",
        message_fingerprint(event.message_id), event.pricing_category,
    )
    return _write_billing_alerts(conn, row["user_id"], row["task_id"])


_BILLING_ALERT_TITLE = "WhatsApp billing blocked — Meta reported a billable message"
_BILLING_ALERT_BODY = (
    "Meta's delivery callback reported that a WhatsApp message istota sent "
    "was billable, so every later WhatsApp send is refused. That message may "
    "already have been charged — the circuit stops the next one, not this "
    "one. Read `istota whatsapp billing-status` for the Meta message id, "
    "check the Meta billing page, then run `istota whatsapp billing-unblock` "
    'or switch `[whatsapp.cloud] billing_policy` to "allow_paid".'
)


def _write_billing_alerts(conn, user_id: str, task_id) -> tuple[object, ...]:
    """The durable rows behind an open billable circuit, one per reader.

    Not `write_delivery_failure`: that one is about a message that reached
    nobody, and this is the opposite — a message that arrived and was charged
    for. The alert has to say so, because the charge is already made and no
    action an operator takes will unmake it; what the circuit buys is that the
    *next* one is not.

    **Addressed to an admin as well as to the recipient, and that is the half
    that is easy to miss.** The circuit is deployment-wide and the body asks
    for an operator action — read the billing page, run a CLI verb, edit a
    config key — but `sent_whatsapp.user_id` is whoever happened to receive the
    charged message. On a multi-user deployment that is one non-admin's inbox,
    and since the circuit trips exactly once nobody ever gets a second copy;
    with `push_off_surface` stripping the failing surface, a user with no other
    route means the notice reaches nobody at all.

    An empty admin file means "everyone is admin" to `Config.is_admin` on a
    single-user config, and writing a row per user would be a fan-out rather
    than an escalation
    — on that shape the recipient's own row is the notice, which on a
    single-user config is the operator's inbox anyway.

    A fixed dedup key per reader, since the circuit is a singleton and only an
    operator reopens it. The Meta message id is in no row at any length: a
    notification body renders on the web panel and through every alert route,
    and the id names a private conversation. `istota whatsapp billing-status`
    prints it in full, which is the private operator surface for it.
    """
    from istota.notifications.resolvers import task_alert  # noqa: PLC0415

    raised = [
        task_alert.write(
            conn, reader,
            dedup_key="whatsapp:billing-blocked",
            title=_BILLING_ALERT_TITLE,
            body=_BILLING_ALERT_BODY,
            params={"task_id": task_id if reader == user_id else None,
                    "status": "billing_blocked"},
        )
        for reader in task_alert.user_and_admins(user_id)
    ]
    return tuple(item for item in raised if item is not None)


def _send_in_flight(conn) -> bool:
    """Whether some send of ours sits between its claim and its settle.

    That interval is exactly what `status = 'pending'` with a claim stamped
    and no id means: `_claim` commits the row `pending` with `claimed_at` set
    *before* the Cloud API call, and `_settle` is what moves it off `pending`
    and writes the id one statement later. An unclaimed `pending` row — the
    hand-written repair `_claim`'s own docstring describes — is not in flight
    and does not count.

    This is the whole bound on parking. Meta cannot produce a status for a
    message before we sent it, and the claim is committed before we send, so
    any status belonging to one of our unsettled sends finds a row here; a
    status that finds none cannot be ours and is discarded exactly as it was
    before. Deployment-wide rather than per-user or per-key, because the
    status carries an id that matches no row — there is nothing on it to scope
    by, which is the situation being recovered from.
    """
    return conn.execute(
        "SELECT 1 FROM sent_whatsapp WHERE status = 'pending' "
        "AND claimed_at IS NOT NULL AND meta_message_id IS NULL LIMIT 1"
    ).fetchone() is not None


def _prune_parked_statuses(conn) -> int:
    """Drop every parked status past the window, and say how many there were.

    Called on **both** paths that touch the table — an attempted park and a
    drain — and on the attempt before its gate rather than after, so a quiet
    deployment still clears itself: a foreign status arriving with nothing in
    flight prunes and then declines to park. Only a deployment receiving no
    status callbacks at all and sending nothing keeps its rows, which is a
    residue bounded by the last window's traffic rather than a leak.

    A pruned row is a status istota held and could not place, so a non-zero
    count is the signal that this number is carrying another application's
    traffic — the thing the old unknown-id warning said, kept here because
    the park path is where that warning stopped being reached.
    """
    dropped = conn.execute(
        # SQLite's own clock, and the window as a bound modifier: `parked_at`
        # is written in `datetime('now')` format and comparing it against a
        # second Python rendering of the same format is one more place for the
        # two to drift.
        "DELETE FROM whatsapp_parked_status WHERE parked_at < datetime('now', ?)",
        (f"-{int(PARKED_STATUS_WINDOW.total_seconds())} seconds",),
    ).rowcount
    if dropped > 0:
        logger.warning(
            "whatsapp.delivery.parked_expired count=%d: statuses for message "
            "ids no send of ours ever claimed, which is what a number shared "
            "with another application looks like",
            dropped,
        )
    return dropped


def _park_status(
    conn, event: WhatsAppDeliveryEvent | WhatsAppParkedStatus,
) -> bool:
    """Hold one status whose message id has not been written yet.

    Returns whether it was parked. `False` means no send was in flight, so the
    id cannot become ours and the caller discards the status as before.

    **Keyed on the fingerprint, never the id.** The row may be about a message
    istota did not send — `_send_in_flight` is deployment-wide and cannot tell
    one of ours from another application's on the same number — and a Meta
    message id names a private conversation, which is why every log line in
    this module fingerprints it. `_drain_parked_statuses` fingerprints the id
    it already holds and looks up by that, so nothing is lost; a foreign
    status's key stays an opaque digest that no send can ever match. Twelve
    hex characters is `message_fingerprint`'s own length, kept so a parked row
    and the log line about it read as the same message; over a table bounded
    to one window's traffic a 48-bit collision is not a risk worth widening
    the value for.
    """
    # Before the gate, not after it: behind the gate the only thing that clears
    # the table is a *successful* park, so a deployment that went quiet — where
    # a stranded row is most likely — would keep its rows for good.
    _prune_parked_statuses(conn)
    if not _send_in_flight(conn):
        return False
    conn.execute(
        # The merge rule is `_observe_pricing`'s, restated because a parked
        # status has not reached it yet: the latest non-NULL observation wins
        # and a billable `true` is never taken back. First-write-wins was
        # written first and inverts that rule for the length of the window —
        # Meta redelivering a batch byte for byte is the common case and
        # carries nothing new, but two genuine callbacks sharing a status
        # (a `failed` seen first without its error code) are not that.
        "INSERT INTO whatsapp_parked_status (message_fingerprint, status, "
        "error_code, billable, pricing_model, pricing_category, pricing_type, "
        "parked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(message_fingerprint, status) DO UPDATE SET "
        "  error_code = COALESCE(excluded.error_code, error_code), "
        "  billable = CASE WHEN billable = 1 OR excluded.billable = 1 THEN 1 "
        "             ELSE COALESCE(excluded.billable, billable) END, "
        "  pricing_model = COALESCE(excluded.pricing_model, pricing_model), "
        "  pricing_category = COALESCE(excluded.pricing_category, pricing_category), "
        "  pricing_type = COALESCE(excluded.pricing_type, pricing_type)",
        (
            message_fingerprint(event.message_id), event.status,
            event.error_code,
            None if event.billable is None else int(event.billable),
            event.pricing_model, event.pricing_category, event.pricing_type,
            db.sql_datetime_now(),
        ),
    )
    logger.info(
        "whatsapp.delivery.parked message=%s status=%s",
        message_fingerprint(event.message_id), event.status,
    )
    return True


def _parked_event(row, meta_message_id: str) -> WhatsAppParkedStatus:
    """One parked row as the event it was, with its id put back.

    The id comes from the caller rather than the row because the row never
    held it — only its fingerprint — and the caller has the real one off the
    `sent_whatsapp` row whose fingerprint selected this.
    """
    return WhatsAppParkedStatus(
        message_id=meta_message_id,
        status=row["status"],
        error_code=row["error_code"],
        billable=None if row["billable"] is None else bool(row["billable"]),
        pricing_model=row["pricing_model"],
        pricing_category=row["pricing_category"],
        pricing_type=row["pricing_type"],
    )


def _drain_parked_statuses(
    config: Config, meta_message_id: str,
) -> tuple[WhatsAppDeliveryRecord | None, tuple[object, ...]]:
    """Replay the statuses parked for an id that has just been written.

    Returns the record the last replayed status left, or `None` when nothing
    was parked, and the alerts they owe — buffered rather than pushed, because
    this holds a write transaction and `.claude/rules/notifications.md` gives
    the reason a push from inside one deadlocks on its own lock.

    Its own transaction, opened here rather than shared with `_settle`. See
    `_settle_async` for the ordering that makes that safe and `_settle` for
    what sharing one cost.

    **Replayed through `apply_delivery_event`, never written straight to the
    row.** That is what keeps a parked status from resurrecting a settled one:
    the ladder refuses a row already in `_TERMINAL_FOR_STATUS`, so a `failed`
    drained ahead of a `delivered` parked after it closes the row and the
    `delivered` is a duplicate. Writing the last status directly would invert
    that, and the one-send contract rests on it.

    `ORDER BY id` is arrival order, and the state the row ends in does not
    depend on it: the ladder compares rank against the row and takes `failed`
    from anywhere, so a monotonic replay lands on the same status whichever
    order it runs in. What it buys is that the intermediate
    transitions and the task-log lines they write read as the sequence Meta
    actually sent, rather than as an order SQLite happened to return.
    """
    fingerprint = message_fingerprint(meta_message_id)
    with db.get_db(config.db_path) as conn:
        _prune_parked_statuses(conn)
        rows = conn.execute(
            "SELECT * FROM whatsapp_parked_status WHERE message_fingerprint = ? "
            "ORDER BY id",
            (fingerprint,),
        ).fetchall()
        if not rows:
            return None, ()
        conn.execute(
            "DELETE FROM whatsapp_parked_status WHERE message_fingerprint = ?",
            (fingerprint,),
        )
        record: WhatsAppDeliveryRecord | None = None
        alerts: tuple[object, ...] = ()
        for row in rows:
            _disposition, applied, raised = apply_delivery_event(
                conn, config, _parked_event(row, meta_message_id),
            )
            if applied is not None:
                record = applied
            alerts = (*alerts, *raised)
        logger.info(
            "whatsapp.delivery.drained message=%s statuses=%d",
            fingerprint, len(rows),
        )
    return record, alerts


def apply_delivery_event(
    conn, config: Config, event: WhatsAppDeliveryEvent | WhatsAppParkedStatus,
):
    """``(disposition, record, alerts)`` for one authenticated status.

    Takes a parked status as well as a live one, which is what makes the
    replay in `_drain_parked_statuses` the same code path rather than a second
    account of the rules below. Only the seven fields both records share are
    read here.

    Monotonic: a status whose rank is no higher than the row's current one is
    stale and changes nothing, which is what makes a `delivered` arriving after
    a `read` a no-op rather than a regression. `failed` is the exception and is
    terminal from any non-terminal state, because Meta reporting a failure
    after a `sent` is new information rather than a late duplicate.

    **Pricing is observed before that ladder and independently of it**, which
    is the one ordering here that is not obvious. Meta may put the pricing on a
    `delivered` that arrives after a `read`, or on a status about a row already
    `failed`; both are correctly refused as state transitions, and reading the
    pricing only on an applied one would throw the evidence away in exactly the
    out-of-order case the ladder exists for. A billable `failed` row is the
    loudest evidence there is — money spent on a message nobody received.

    Alerts are *returned* rather than pushed: this runs inside the webhook's
    open write transaction, and a push from in here would open a second
    connection against the lock this one holds, wait out the full busy timeout
    and raise into a never-raises contract. A tuple because one status can owe
    two — a failure notice and a circuit notice are different things with
    different dedup keys, and a status can carry both.
    """
    row = conn.execute(
        "SELECT * FROM sent_whatsapp WHERE meta_message_id = ?", (event.message_id,),
    ).fetchone()
    if row is None:
        # Meta mints the message id in its reply to the send, so a status for
        # one of our own messages can arrive before `_settle` has written it.
        # Held rather than discarded while that is possible, because a `failed`
        # dropped here leaves the row `accepted` for good and raises no alert
        # (ISSUE-490); `_settle_async` replays it the moment the id lands.
        #
        # Guarded, and the guard is the point rather than caution: this branch
        # used to be a log line and a return, so it could not fail, and it now
        # runs three statements against a table `init_db` may not have created
        # yet on a half-upgraded deployment. `handle_whatsapp_batch` lets any
        # exception roll the whole batch back to a 503, which Meta retries into
        # the same deterministic failure — so a park that cannot happen falls
        # through to the discard that was the only behaviour before.
        try:
            parked = _park_status(conn, event)
        except sqlite3.Error:
            logger.warning("whatsapp.delivery.park_failed", exc_info=True)
            parked = False
        if parked:
            return "delivery_parked", None, ()
        # Acknowledged and bounded. A message id istota did not send is
        # ordinary on a number that has ever been used by another application,
        # and the id is fingerprinted rather than logged: it names a private
        # conversation.
        logger.warning(
            "whatsapp.delivery.unknown_message message=%s status=%s",
            message_fingerprint(event.message_id), event.status,
        )
        return "delivery_unknown", None, ()

    alerts = _observe_pricing(conn, config, row, event)

    current = row["status"]
    if current in _TERMINAL_FOR_STATUS:
        return "delivery_duplicate", _record(row), alerts
    if event.status != "failed" and (
        _STATUS_RANK.get(event.status, -1) <= _STATUS_RANK.get(current, -1)
    ):
        return "delivery_stale", _record(row), alerts

    now = db.sql_datetime_now()
    conn.execute(
        # COALESCE on the error code: a row that later takes any other write
        # must not lose the public code the task alert and the admin view read.
        "UPDATE sent_whatsapp SET status = ?, error_code = COALESCE(?, error_code), "
        "updated_at = ? WHERE id = ?",
        (event.status, event.error_code, now, row["id"]),
    )
    updated = conn.execute(
        "SELECT * FROM sent_whatsapp WHERE id = ?", (row["id"],),
    ).fetchone()
    from istota.relay.relays import reconcile_question_delivery, reconcile_return_delivery

    from istota.relay.requests import reconcile_self_send_delivery

    reconcile_self_send_delivery(conn, logical_key=updated["logical_key"], status=updated["status"], error_code=updated["error_code"])
    reconcile_question_delivery(conn, logical_key=updated["logical_key"], status=updated["status"])
    reconcile_return_delivery(conn, logical_key=updated["logical_key"], status=updated["status"], message_id=updated["meta_message_id"])
    record = _record(updated)
    _log_transition(conn, record, updated["task_id"])
    logger.info(
        "whatsapp.delivery.updated task_id=%s message=%s status=%s error_code=%s",
        updated["task_id"], message_fingerprint(event.message_id),
        event.status, event.error_code,
    )
    if event.status == "failed":
        failure_alert = _write_failure_alert(
            conn, record, updated["user_id"], updated["task_id"],
        )
        if failure_alert is not None:
            alerts = (*alerts, failure_alert)
    return "delivery_updated", record, alerts


# ---------------------------------------------------------------------------
# Configuration probe
# ---------------------------------------------------------------------------


def is_whatsapp_configured(config: Config, user_id: str) -> bool:
    """Whether a WhatsApp route can reach this user at all.

    **Enrollment, not policy.** The service window is deliberately absent: it
    reopens by itself the moment the user writes in, and answering False while
    it is shut would make `heartbeat.check_heartbeats` skip the alert outright
    rather than record `window_closed` and say so off-surface. The gates here
    are the ones that will still be true in an hour — the transport, the
    binding, the opt-out, a hold, the billing circuit, which only an operator clears,
    and the monthly cap, which only the calendar clears.

    The cap is read *against the template*, which is the one subtlety: on a
    paid deployment with an approved template a closed window still has a
    route, so an exhausted service allowance is not the end of the surface.

    The two cost gates read `metered` for the reason `_gate` does, and the
    template one reads `supports_templates` beside it — this function restates
    that gate's arms rather than calling it because it deliberately leaves the
    window out, so it cannot simply be `_gate(...) == "pending"`.
    """
    from ...config import whatsapp_config_errors

    if not config.whatsapp.enabled or whatsapp_config_errors(config):
        return False
    adapter = active_adapter(config)
    if adapter is None:
        return False
    caps = adapter.caps
    try:
        with db.get_db(config.db_path) as conn:
            binding = db.get_whatsapp_binding(conn, user_id)
            if binding is None or not _destination(binding, caps):
                return False
            if binding.opted_out_at is not None or binding.held_at is not None:
                return False
            if (
                caps.metered
                and config.whatsapp.cloud.billing_policy == "free_guard"
                and db.whatsapp_billing_block(conn) is not None
            ):
                return False
            has_template = caps.supports_templates and template_available(config)
            if caps.metered and not has_template and _service_budget_exhausted(
                conn, config, quota_month(config)
            ):
                return False
    except sqlite3.Error:
        logger.warning("whatsapp.configured.unavailable", exc_info=True)
        return False
    return True


__all__ = [
    "group_room_for_task",
    "is_group_task",
    "SERVICE_WINDOW",
    "TEMPLATE_PARAMETER_LIMIT",
    "TRUNCATION_SUFFIX",
    "WHATSAPP_INTERACTIVE_BODY_LIMIT",
    "WHATSAPP_TEXT_LIMIT",
    "active_adapter",
    "apply_delivery_event",
    # Public because `doctor.whatsapp.billing` reads them, and on the precedent
    # `.claude/rules/doctor.md` records for `executor.mask_shadowed_by`: a
    # check asks the owning module's own predicate rather than reaching through
    # an underscore or keeping a copy, so a rename here breaks visibly.
    "attempt_limit",
    "confirmation_body_budget",
    "current_destination",
    "deliver_whatsapp",
    "is_whatsapp_configured",
    "quota_month",
    "service_attempts_used",
    "render_template_parameter",
    "render_whatsapp",
    "service_window_open",
    "template_available",
]
