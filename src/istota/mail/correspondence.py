"""Per-user inbound mail settings: whether first-contact mail from a stranger is
answered without asking, whether a correspondent's turn loads ``USER.md``, and
the model the user's mail runs on.

The first two are tri-state profile columns stored the way ``outbound_approval`` is:
``""`` is unset, ``"on"`` and ``"off"`` are a choice. Unset answering follows
``[email] answer_unknown_senders_default``; unset ``correspondent_user_md`` is on
unless answering resolves on for that user, because once strangers reach a turn
without the user's ``yes`` the profile should stay out by default. An account
nobody reads (`notifications.keepers`) is the exception: its ``USER.md`` holds
the instructions for answering its mail, so unset is always on.

Neither belongs to :mod:`istota.mail.outbound_policy` (they change nothing
outbound), to ``Config.is_trusted_email_sender`` (trust) or to
:mod:`istota.rooms.scopes` (reach, which should not hold mail config), and both
are read from more than one place, hence a module of their own.

The ``resolve_*`` functions and `correspondent_loads_user_md` take stored
values the caller already holds. ``correspondent_user_md`` is reach, so it is
read from the profile row at the task, as ``correspondent_scopes`` is, and the
settings page reads the same row. Only `answers_unknown_senders`, the inbound
poller's question, reads the ``config.users`` snapshot, which the daemon
overlays from those rows.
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
    """``"on"``, ``"off"`` or ``""``, in any case; anything else warns once and
    reads as unset."""
    value = chosen.strip().lower() if isinstance(chosen, str) else ""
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
    config: "Config | None", chosen: object, *, answers_unknown: bool, user_id: str = "",
) -> bool:
    value = _choice("correspondent_user_md", chosen, user_id)
    if value:
        return value == "on"
    return not answers_unknown


def answers_unknown_senders(config: "Config", user_id: str) -> bool:
    user = config.users.get(user_id)
    chosen = getattr(user, "answer_unknown_senders", "") if user else ""
    return resolve_answer_unknown_senders(config, chosen, user_id)


def correspondent_loads_user_md(
    config: "Config | None",
    *,
    answer_unknown_senders: object,
    correspondent_user_md: object,
    user_id: str = "",
    answered_unknown: bool = False,
    unmonitored: bool = False,
) -> bool:
    """Whether a correspondent's turn loads ``USER.md`` and overlays, from the
    two values stored on the profile row.

    The task (`rooms.scopes.correspondent_scopes`) and the settings page both
    pass the row's values, never the ``config.users`` snapshot. Without a
    config the install default is unknown, so an unset answer reads as on,
    which can only leave the profile out. ``answered_unknown`` is a turn in a
    thread a stranger's first mail opened without a yes: only an explicit
    ``on`` loads there, since answering may have been turned off since.
    ``unmonitored`` is that nobody reads the account: only an explicit ``off``
    leaves its profile out.
    """
    if unmonitored:
        return _choice("correspondent_user_md", correspondent_user_md, user_id) != "off"
    if answered_unknown:
        return _choice("correspondent_user_md", correspondent_user_md, user_id) == "on"
    if config is None:
        answers_unknown = _choice(
            "answer_unknown_senders", answer_unknown_senders, user_id,
        ) != "off"
    else:
        answers_unknown = resolve_answer_unknown_senders(
            config, answer_unknown_senders, user_id,
        )
    return resolve_correspondent_user_md(
        config, correspondent_user_md, answers_unknown=answers_unknown, user_id=user_id,
    )


def mail_model_selection(config: "Config", value: object, *, is_admin: bool) -> str:
    """What `user_profiles.mail_model` stores for the model a person chose:
    ``model[:effort]``, or ``""`` for the deployment's own.

    Judged as a room's model is, on the brain mail runs on and its default
    provider. There is no provider column beside it, so a model of another
    provider is refused. Raises ``ValueError`` with a sentence for a person.
    """
    from istota.brain import resolve_brain_kind
    from istota.brain._resolve import ResolveError, describe_resolve_error, select_for_person

    if value is not None and not isinstance(value, str):
        raise ValueError("The model for mail must be a model name.")
    chosen = (value or "").strip()
    if not chosen:
        return ""
    kind = resolve_brain_kind("email", config.brain).kind
    selected = select_for_person(chosen, config, kind=kind, provider=None, is_admin=is_admin)
    if isinstance(selected, ResolveError):
        raise ValueError(describe_resolve_error(selected))
    if selected.provider_changed:
        raise ValueError(f"{chosen} belongs to another provider than the one mail runs on.")
    if selected.resolution.brain_default:
        return ""
    return f"{selected.model}:{selected.effort}" if selected.effort else selected.model


def mail_model(config: "Config", user_id: str) -> str:
    """The stored choice for this user's mail, off the ``config.users`` snapshot."""
    return str(getattr(config.users.get(user_id), "mail_model", "") or "").strip()
