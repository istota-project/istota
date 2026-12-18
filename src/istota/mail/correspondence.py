"""Per-user inbound mail settings: whether first-contact mail from a stranger is
answered without asking, and whether a correspondent's turn loads ``USER.md``.

Both are tri-state profile columns stored the way ``outbound_approval`` is:
``""`` is unset, ``"on"`` and ``"off"`` are a choice. Unset answering follows
``[email] answer_unknown_senders_default``; unset ``correspondent_user_md`` is on
unless answering resolves on for that user, because once strangers reach a turn
without the user's ``yes`` the profile should stay out by default.

Neither belongs to :mod:`istota.mail.outbound_policy` (they change nothing
outbound), to ``Config.is_trusted_email_sender`` (trust) or to
:mod:`istota.rooms.scopes` (reach, which should not hold mail config), and both
are read from more than one place, hence a module of their own.

The ``resolve_*`` functions take a stored value the caller already holds, for
the settings page, which reads the profile row rather than the ``config.users``
snapshot that can trail a save by a second.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

SETTING_VALUES = ("", "on", "off")

# Warn once per (user, field, value): both are read on every inbound mail.
_warned: set[tuple[str, str, str]] = set()


def _choice(field: str, chosen: object, user_id: str) -> str:
    """``"on"``, ``"off"`` or ``""``; anything else warns once and reads as unset."""
    value = chosen.strip() if isinstance(chosen, str) else ""
    if value in SETTING_VALUES:
        return value
    key = (user_id, field, repr(chosen))
    if key not in _warned:
        _warned.add(key)
        logger.warning(
            "Unknown %s %r for user %s; treating as unset", field, chosen, user_id,
        )
    return ""


def resolve_answer_unknown_senders(config: "Config", chosen: object, user_id: str = "") -> bool:
    value = _choice("answer_unknown_senders", chosen, user_id)
    if value:
        return value == "on"
    return bool(config.email.answer_unknown_senders_default)


def resolve_correspondent_user_md(
    config: "Config", chosen: object, *, answers_unknown: bool, user_id: str = "",
) -> bool:
    value = _choice("correspondent_user_md", chosen, user_id)
    if value:
        return value == "on"
    return not answers_unknown


def answers_unknown_senders(config: "Config", user_id: str) -> bool:
    user = config.users.get(user_id)
    chosen = getattr(user, "answer_unknown_senders", "") if user else ""
    return resolve_answer_unknown_senders(config, chosen, user_id)


def correspondent_loads_user_md(config: "Config", user_id: str) -> bool:
    user = config.users.get(user_id)
    chosen = getattr(user, "correspondent_user_md", "") if user else ""
    return resolve_correspondent_user_md(
        config, chosen,
        answers_unknown=answers_unknown_senders(config, user_id),
        user_id=user_id,
    )
