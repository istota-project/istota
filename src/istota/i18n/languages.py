"""A user's language: the tags istota accepts, the operator's list, and the read.

`user_profiles.language` holds a normalized BCP 47 tag, or '' for a user who
never chose. `language_for` is the one read every renderer asks: the stored tag
when the operator still lists it under `[i18n] languages`, else English. A tag
the operator later removes reads as English and stays in the row, so listing
the language again brings the setting back.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from babel import Locale

    from istota.config import Config

logger = logging.getLogger("istota.i18n")

ENGLISH = "en"

# Longer than any real tag (language-Script-REGION is at most 11), short enough
# that a hostile value costs Babel nothing.
_MAX_TAG_CHARS = 35

# Users whose stored value Babel cannot parse, warned about once per process.
_warned_users: set[str] = set()


def normalize(value: object) -> str:
    """The canonical tag for ``value``: ``"pl"``, ``"pt-BR"``, ``"zh-Hant"``.

    '' for '' or None. ValueError for anything Babel cannot parse, never
    Babel's own exception, so callers catch one type.
    """
    from babel import Locale, UnknownLocaleError

    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("a language tag must be a string")
    text = value.strip()
    if not text:
        return ""
    if len(text) > _MAX_TAG_CHARS:
        raise ValueError("a language tag is at most 35 characters")
    try:
        locale = Locale.parse(text.replace("_", "-"), sep="-")
    except (ValueError, TypeError, UnknownLocaleError):
        raise ValueError(f"not a language tag: {text!r}") from None
    if locale.variant:
        raise ValueError(f"not a language tag: {text!r}")
    return "-".join(part for part in (locale.language, locale.script, locale.territory) if part)


def allowed(config: Config) -> tuple[str, ...]:
    """The languages a user may choose: English first, then the operator's list.

    The loader already normalized the list; a ``Config`` built without it may
    hold anything, so an entry that does not parse is left out here.
    """
    tags = [ENGLISH]
    for entry in config.i18n.languages:
        try:
            tag = normalize(entry)
        except ValueError:
            continue
        if tag and tag not in tags:
            tags.append(tag)
    return tuple(tags)


def language_for(conn: sqlite3.Connection, config: Config, user_id: str) -> str:
    """The language istota writes to ``user_id`` in. Never raises.

    English when `[i18n]` is off, when the user never chose, when the stored tag
    is no longer listed, and when the row cannot be read.
    """
    if not config.i18n.enabled:
        return ENGLISH
    try:
        row = conn.execute(
            "SELECT language FROM user_profiles WHERE user_id = ?", (user_id,),
        ).fetchone()
    except sqlite3.Error as exc:
        logger.warning("Could not read the language of %s: %s", user_id, type(exc).__name__)
        return ENGLISH
    stored = row[0] if row is not None else ""
    if not stored:
        return ENGLISH
    try:
        tag = normalize(stored)
    except ValueError:
        if user_id not in _warned_users:
            _warned_users.add(user_id)
            logger.warning("The stored language of %s is not a tag; using English", user_id)
        return ENGLISH
    return tag if tag in allowed(config) else ENGLISH


def options(config: Config) -> list[dict]:
    """``[{"code", "name"}]`` for the settings page, each name in its own language.

    Empty when `[i18n]` is off, which hides the field.
    """
    if not config.i18n.enabled:
        return []
    out = []
    for tag in allowed(config):
        locale = babel_locale(tag)
        out.append({"code": tag, "name": locale.get_display_name(locale) or tag})
    return out


def babel_locale(tag: str) -> Locale:
    from babel import Locale

    return Locale.parse(tag, sep="-")
