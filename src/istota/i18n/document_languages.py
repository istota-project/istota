"""The languages text in a picture is read in.

`user_profiles.document_languages` is an ordered list of tags, separate from
`language`, which is the one istota writes to the user in. `resolve` is the one
answer every OCR caller takes: the languages a call names, else the user's
document languages, else their istota language, with English last.

**No language is listed here.** What can be read is what Tesseract says is
installed, and Babel's CLDR data maps its codes to tags, so a new language pack
needs no change. A tag is stored without its territory, which no language data
depends on, and with its script only where that is not the language's usual one.
A Tesseract code that no tag covers (a historical language, a ``_vert`` or
``_old`` variant) stands for itself.
"""

from __future__ import annotations

import logging
import re
import subprocess
import threading
import time
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass, field
from functools import lru_cache
from typing import TYPE_CHECKING

from istota.i18n.languages import ENGLISH, language_for, normalize
from istota.lib import sqlite_util
from istota.sandbox.child_env import clean_env

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger("istota.i18n.document_languages")

#: How many languages a user or a call may name. Each one costs time, and a
#: long list reads worse than a short one.
MAX_LANGUAGES = 3

# Tesseract's data for finding a page's script and for formulas.
_NOT_LANGUAGES = frozenset({"osd", "equ"})

# `sandbox/decode_child` holds a code to the same pattern before Tesseract sees it.
_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_]{1,31}")
_BARE_CODE = re.compile(r"[a-z]{3}")
_CODE_WITH_VARIANT = re.compile(r"[a-z]{3}(?:_[a-z]{3,})+")

_LIST_TIMEOUT_SECONDS = 5.0
_KEEP_SECONDS = 600.0
# A listing that failed once under load is not remembered for long.
_KEEP_FAILURE_SECONDS = 30.0


# --------------------------------------------------------------------------
# tags
# --------------------------------------------------------------------------


def canonical(value: object) -> str:
    """The stored form of ``value``, a language tag or a Tesseract code.

    '' for a blank. ValueError for anything else. Shape only: whether the
    language is installed is `Installed.code`.
    """
    if not isinstance(value, str):
        raise ValueError("a language must be a string")
    text = value.strip()
    if _CODE_WITH_VARIANT.fullmatch(text):
        return _tag_of_code(text)
    try:
        tag = normalize(text)
    except ValueError:
        if _BARE_CODE.fullmatch(text):
            return text
        raise
    return _reduced(tag) if tag else ""


def canonical_list(value: object) -> list[str]:
    """``value`` as the profile stores it: canonical, no repeats, at most `MAX_LANGUAGES`."""
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError("document_languages must be a list of language tags")
    tags = list(dict.fromkeys(tag for tag in map(canonical, value) if tag))
    if len(tags) > MAX_LANGUAGES:
        raise ValueError(f"at most {MAX_LANGUAGES} document languages can be chosen")
    return tags


def _reduced(tag: str) -> str:
    """``tag`` without its territory, and without a script that goes without saying."""
    from babel.core import get_global

    from istota.i18n.languages import babel_locale

    locale = babel_locale(tag)
    language, script = locale.language, locale.script
    # CLDR gives a written standard its language as parent: Tesseract has
    # Norwegian and neither Bokmål nor Nynorsk.
    parent = get_global("parent_exceptions").get(language, "")
    if parent and parent != "root" and "_" not in parent:
        language = parent
    return f"{language}-{script}" if script and script != _usual_script(language) else language


def _usual_script(language: str) -> str:
    from babel.core import get_global

    parts = get_global("likely_subtags").get(language, "").split("_")
    return parts[1] if len(parts) > 1 else ""


@lru_cache(maxsize=512)
def _tag_of_code(code: str) -> str:
    """The tag a Tesseract code answers, or the code itself where none does."""
    base, _, variant = code.partition("_")
    try:
        tag = _reduced(normalize(base))
        if not variant:
            return tag
        script = _script_of(variant)
        if not script:
            return code
        tag = f"{tag}-{script}" if script != _usual_script(tag) else tag
        return tag if _reduced(normalize(tag)) == tag else code
    except ValueError:
        return code


def _script_of(variant: str) -> str:
    """The script a code's suffix names: its ISO code, or the start of its English name.

    Exactly one script has to match, so ``old`` is none of the nine that do.
    """
    from babel import Locale

    names = Locale("en").scripts
    if variant.title() in names:
        return variant.title()
    found = [script for script, name in names.items() if name.lower().startswith(variant)]
    return found[0] if len(found) == 1 else ""


# --------------------------------------------------------------------------
# what is installed
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Installed:
    """Tesseract's languages: the code for each tag."""

    by_tag: dict[str, str] = field(default_factory=dict)

    @classmethod
    def of(cls, codes: Iterable[str]) -> Installed:
        by_tag: dict[str, str] = {}
        for code in sorted(codes):
            if _CODE.fullmatch(code) and code not in _NOT_LANGUAGES:
                by_tag.setdefault(_tag_of_code(code), code)
        return cls(by_tag)

    def code(self, tag: str) -> str:
        """Tesseract's code for a canonical ``tag``, or ''."""
        return self.by_tag.get(tag, "")


_cached: tuple[float, Installed | None] | None = None
_listing = threading.Lock()


def installed() -> Installed | None:
    """What `tesseract --list-langs` names, kept for some minutes.

    None when Tesseract is missing or does not answer.
    """
    global _cached
    with _listing:
        now = time.monotonic()
        if _cached is None or now >= _cached[0]:
            codes = _list_codes()
            found = None if codes is None else Installed.of(codes)
            keep = _KEEP_FAILURE_SECONDS if found is None else _KEEP_SECONDS
            _cached = (now + keep, found)
        return _cached[1]


def forget_installed() -> None:
    """Ask Tesseract again at the next `installed`."""
    global _cached
    with _listing:
        _cached = None


def _list_codes() -> list[str] | None:
    try:
        listed = subprocess.run(
            ["tesseract", "--list-langs"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
            timeout=_LIST_TIMEOUT_SECONDS,
            # What the decode child is given to find the same program and data.
            env=clean_env(("PATH", "TESSDATA_PREFIX")),
        )
    except FileNotFoundError:
        return None
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not list Tesseract's languages: %s", type(exc).__name__)
        return None
    if listed.returncode != 0:
        logger.warning("Could not list Tesseract's languages: exit %d", listed.returncode)
        return None
    # The heading and a `script/Latin` are not codes.
    lines = (line.strip() for line in listed.stdout.splitlines())
    return [line for line in lines if _CODE.fullmatch(line)]


# --------------------------------------------------------------------------
# which ones a call uses
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class OcrLanguages:
    """What one OCR call reads with.

    ``codes`` goes to the decode child and ``languages`` names the same in
    tags; no codes is Tesseract's own default, English. ``missing`` is what was
    asked for and is not installed.
    """

    codes: tuple[str, ...] = ()
    languages: tuple[str, ...] = (ENGLISH,)
    missing: tuple[str, ...] = ()


# (user, tag) pairs warned about, once per process.
_warned: set[tuple[str, str]] = set()


def resolve(
    config: "Config | None", user_id: str, requested: Iterable[str] | None = None,
) -> OcrLanguages:
    """The languages for one OCR call, English last. Never raises.

    ``requested`` is what this call names, from `parse_requested`; without it
    the user's own choice counts. A language with no data is left out and
    reported in ``missing``.
    """
    wanted = list(requested) if requested is not None else _chosen_by(config, user_id)
    found = installed()
    codes: dict[str, str] = {}
    missing = []
    for tag in wanted[:MAX_LANGUAGES]:
        code = found.code(tag) if found is not None else ""
        if code:
            codes[tag] = code
        elif tag != ENGLISH:
            missing.append(tag)
    if ENGLISH not in codes and found is not None and found.code(ENGLISH):
        codes[ENGLISH] = found.code(ENGLISH)
    if not codes:
        return OcrLanguages(missing=tuple(missing))
    return OcrLanguages(tuple(codes.values()), tuple(codes), tuple(missing))


def codes_for(config: "Config | None", user_id: str) -> tuple[str, ...]:
    """`resolve`'s codes for a daemon pass over a user's pictures, logging a missing one.

    Not for a skill CLI, whose log lines reach the model: there `missing` goes
    in the answer, where the turn may see it.
    """
    chosen = resolve(config, user_id)
    if installed() is not None:
        for tag in chosen.missing:
            if (user_id, tag) not in _warned:
                _warned.add((user_id, tag))
                logger.warning("Tesseract has no data for %s, a document language of %s", tag, user_id)
    return chosen.codes


def _chosen_by(config: "Config | None", user_id: str) -> list[str]:
    """The user's document languages, else their istota language."""
    if config is None or not user_id:
        return [ENGLISH]
    from istota.user_profiles import stored_document_languages

    try:
        with closing(sqlite_util.connect_read_only(config.db_path)) as conn:
            chosen = readable(stored_document_languages(conn, user_id))
            return chosen or [canonical(language_for(conn, config, user_id))]
    except Exception as exc:  # noqa: BLE001 - English text beats no text
        logger.warning("Could not read the document languages of %s: %s", user_id, type(exc).__name__)
        return [ENGLISH]


def readable(stored: Iterable[str]) -> list[str]:
    """The entries of a stored list that are languages, as many as may count."""
    return canonical_all(stored)[:MAX_LANGUAGES]


def canonical_all(entries: Iterable[str]) -> list[str]:
    """Each entry's canonical tag, once. One that is no language is left out."""
    tags: list[str] = []
    for entry in entries:
        try:
            tag = canonical(entry)
        except ValueError:
            continue
        if tag and tag not in tags:
            tags.append(tag)
    return tags


def parse_requested(text: str) -> list[str]:
    """The languages in a call's comma-separated ``text``, for `resolve`.

    A real language with no data passes, and `resolve` reports it. ValueError,
    naming what is available, for a word that is no language.
    """
    found = installed()
    tags = []
    for entry in (part.strip() for part in text.split(",")):
        if not entry:
            continue
        try:
            tag = canonical(entry)
            if found is not None and not found.code(tag):
                normalize(tag)
        except ValueError:
            raise ValueError(f"unknown language {entry[:40]!r}{_available(found)}") from None
        if tag not in tags:
            tags.append(tag)
    if not tags:
        raise ValueError(f"no language was named{_available(found)}")
    if len(tags) > MAX_LANGUAGES:
        raise ValueError(f"at most {MAX_LANGUAGES} languages can be named for one image")
    return tags


def _available(found: Installed | None) -> str:
    return "" if found is None else f"; available: {', '.join(sorted(found.by_tag))}"


# --------------------------------------------------------------------------
# the settings page
# --------------------------------------------------------------------------


def options(stored: Iterable[str] = ()) -> list[dict]:
    """``[{"code", "name"}]`` for each installed language, by English name.

    Empty when the installed ones are not known. A vertical or older variant,
    and a language CLDR has no name for, can be named by code but is offered
    only while it is ``stored``. Names are in English alone: a language's own
    name would load its whole CLDR data, some 80 MB for all of them.
    """
    found = installed()
    if found is None:
        return []
    kept = set(stored)
    languages = [tag.partition("-")[0] for tag in found.by_tag if "_" not in tag]
    out = []
    for tag in found.by_tag:
        language = tag.partition("-")[0]
        # Beside its sibling in another script, a language says which one it is.
        script = "" if "-" in tag or languages.count(language) < 2 else _usual_script(language)
        name = _english_name(f"{tag}-{script}" if script else tag)
        if name or tag in kept:
            out.append({"code": tag, "name": name or tag})
    return sorted(out, key=lambda option: option["name"].casefold())


def _english_name(tag: str) -> str:
    """``tag`` in English, '' where CLDR has no name for it."""
    from babel import Locale

    english = Locale("en")
    language, _, script = tag.partition("-")
    name = english.languages.get(language, "")
    return f"{name} ({english.scripts[script]})" if name and script else name
