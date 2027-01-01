"""The mechanical things every notification source said for itself.

A source owns its keys, its close predicate and its wording, and the package
docstring is emphatic that keeping those in one file per source is what makes
them checkable. None of that moves here. What moves is the part that was
identical in every file and that three of the six modules documented by pointing
at a fourth — "verbatim — see the confirmation source", which is a comment where
an import belongs, and which is exactly the shape the audit found had already
gone stale elsewhere in the tree.

Most of the helpers each replace a body that was byte-identical bar a noun:

- :func:`object_dedup_key` — the ``{prefix}:{id}`` spelling. The *prefix* stays
  in each source, because that literal is the load-bearing half: idempotency
  comes from ``UNIQUE (user_id, source, dedup_key)``, and one character of drift
  between a producer and the backfill means every held item shows twice,
  permanently, with only one of the two closable. ``task_alert`` builds its five
  keys through ``_slug`` and does not use this.
- :func:`row_kwargs` — the argument set handed to
  :func:`istota.notifications.store.write_notification`. Every default here is
  that function's own default, so a source omitting a key and a source passing
  it as ``None`` are the same call.
- :func:`resolve_for` — the close, which is one ``resolve_by_object`` call in
  all five object-backed sources.
- :func:`resolve_for_everyone` — the same close for an object whose rows several
  users hold.
- :func:`coerce_object_id` — ``object_id`` read back as an integer.

**A view's body is markdown**, drawn by one renderer in the bell
(`renderNotice`), so a blank line starts a paragraph. :func:`md_quote` sets
somebody's text apart, and :func:`md_literal` is for text that has to be read
character for character.

**There is no ``link`` parameter on :func:`row_kwargs`, deliberately.** No source
passes one today, and one of them must never be able to: ``task_alert`` carries
model-authored text out of the sandbox, a ``link`` is rendered into an anchor,
and its module docstring commits to never reading one that was stored.
A helper that offered the field would make that a thing to keep getting right
rather than a thing that cannot happen.

**The logger is a parameter** so a warning about a malformed row is still
attributed to the source that owns the row rather than to this file. Cheap, and
it keeps the log readable when one source starts producing them.

Imports nothing from the package at module scope, matching every other module in
here — a producer on a daemon hot path imports its source module directly, and
these are cheap by construction.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import logging
    import sqlite3

    from istota.notifications.sources import NotificationRow
    from istota.notifications.store import RaiseResult


def pushing_only(result: "RaiseResult | None", text: str) -> "RaiseResult | None":
    """``result`` with its push cut to its title and ``text``, the row untouched.

    For a row whose stored body is somebody's words, or is wrong for this one
    push: the bell keeps the row, and the push, which can land in a room,
    carries only the notice (#638).
    """
    from dataclasses import replace

    if result is None:
        return None
    return replace(result, text=f"{result.title}\n\n{text}")


# Inline markup anywhere, plus `&` (entities), `#`, and `:` so no scheme
# (`https:`, `mailto:`) is left for linkify; a backslash before any ASCII
# punctuation is a CommonMark escape on web (markdown-it) and Talk.
_MD_INLINE = re.compile(r"([\\`*_\[\]<>~|#&:])")
_MD_LINE_START = re.compile(r"^([-+=])|^(\d+)([.)])")
# Markdown drops the first and makes a code block of a wide one at a line's start.
_SPACES = re.compile(r"^[ \t]+|[ \t]{2,}")


def md_literal(text: str) -> str:
    """`text` inert as markdown: shown as written, with no link, image, list,
    heading or emphasis of its own. Every `:` and each `//` is escaped, since
    linkify takes a scheme or a protocol-relative `//host` as a link."""
    lines = []
    for line in text.split("\n"):
        line = _MD_INLINE.sub(r"\\\1", line).replace("//", "/\\/")
        line = _MD_LINE_START.sub(lambda m: f"\\{m[1]}" if m[1] else f"{m[2]}\\{m[3]}", line)
        lines.append(_SPACES.sub(lambda m: "\u00a0" * len(m[0].replace("\t", "    ")), line))
    return "\n".join(lines)


def shortened(text: str, limit: int) -> str:
    """`text` in at most `limit` characters, cut after a word and marked with `…`."""
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    space = max(cut.rfind(" "), cut.rfind("\n"))
    return (cut[:space] if space > limit // 2 else cut).rstrip() + "…"


def md_quote(text: str) -> str:
    """`text` as a markdown quote. Every line is marked, so nothing in it ends the quote."""
    return "\n".join(f"> {line}" if line.strip() else ">" for line in text.strip("\n").splitlines())


def object_dedup_key(prefix: str, value: object) -> str:
    """``{prefix}:{value}``.

    The prefix is the source's own literal and stays in the source's own file;
    what is shared is only the separator and the coercion. See the module
    docstring for why that split is where it is.
    """
    return f"{prefix}:{value}"


def row_kwargs(
    *,
    source: str,
    dedup_key: str,
    title: str,
    severity: str,
    body: str = "",
    actionable: bool = False,
    object_type: str | None = None,
    object_id: str | None = None,
    params: dict | None = None,
    room_token: str | None = None,
    purpose: str = "alert",
) -> dict:
    """The keyword arguments for ``write_notification``, as one dict.

    A dict rather than a call, because three sources need the same argument set
    at more than one entry point — ``connected_service`` writes it three ways
    (inside a caller's transaction, through the store's own connection, and from
    a skill CLI's short-lived one) and had already factored exactly this out for
    itself.

    Every default matches ``write_notification``'s own, so a source that used to
    omit ``params`` and one that passes ``None`` produce the identical call.
    """
    return {
        "source": source,
        "dedup_key": dedup_key,
        "title": title,
        "body": body,
        "severity": severity,
        "actionable": actionable,
        "object_type": object_type,
        "object_id": object_id,
        "params": params,
        "room_token": room_token,
        "purpose": purpose,
    }


def resolve_for(
    conn: "sqlite3.Connection",
    user_id: str,
    source: str,
    object_type: str,
    object_id: object,
    *,
    by: str,
) -> int:
    """Close this user's open row for one object. Returns the rows closed."""
    from istota.notifications.store import resolve_by_object

    return resolve_by_object(
        conn, user_id, source, object_type, str(object_id), by=by,
    )


def resolve_for_everyone(
    conn: "sqlite3.Connection",
    source: str,
    object_type: str,
    object_id: object,
    *,
    by: str,
) -> None:
    """Close the open rows of one object, whoever holds them.

    By row and not by who would get one now: an admin may have lost that since."""
    holders = conn.execute(
        "SELECT user_id FROM notifications "
        "WHERE source = ? AND object_type = ? AND object_id = ? AND state = 'open'",
        (source, object_type, str(object_id)),
    ).fetchall()
    for (user_id,) in holders:
        resolve_for(conn, user_id, source, object_type, object_id, by=by)


def coerce_object_id(
    row: "NotificationRow",
    *,
    noun: str,
    logger: "logging.Logger",
    positive: bool = False,
) -> int | None:
    """The row's ``object_id`` as an integer, or ``None`` if it is not one.

    Coerced before it is ever interpolated into a path. ``object_id`` is opaque
    TEXT, so an id of ``1/../../admin/x`` would otherwise build a
    server-supplied path the client POSTs with the session cookie. The runtime
    allowlist in ``list_open`` is the backstop behind this, not a substitute for
    it — a resolver that hands the allowlist a hostile value has already
    admitted it does not know what its own ids look like.

    ``positive`` additionally refuses ``0`` and below. One source asks for it:
    ``health_panel`` opens a *different database* on the strength of the id, and
    a panel id is an AUTOINCREMENT rowid, so a non-positive value names no panel
    that has ever existed — the row is malformed rather than stale-but-live, and
    resolving a user's health module to look one up is work done on a value
    already known to be wrong.
    """
    try:
        value = int(str(row.object_id).strip())
    except (TypeError, ValueError):
        logger.warning(
            "notification %s names a non-numeric %s id %r",
            row.id, noun, row.object_id,
        )
        return None
    if positive and value <= 0:
        logger.warning(
            "notification %s names an impossible %s id %r",
            row.id, noun, row.object_id,
        )
        return None
    return value
