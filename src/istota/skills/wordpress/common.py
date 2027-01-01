"""Small helpers every verb module shares: paging arguments, a total header,
the lookup command an ambiguous write reports, and the confirmation gate with
the rule for which items need it.

A module of its own so `media` (which `content`'s post writes upload through)
and `admin` and `generic` do not have to import `content`.
"""

from __future__ import annotations

import json
import os
import shlex
import stat

from istota.sandbox.host_paths import open_resolved

from .client import WordPressError, fence, raw_text, selector

MAX_LIMIT = 100
#: Statuses a reader outside the editing team can see, or will on a date.
LIVE_STATUSES = frozenset({"publish", "future", "private"})
#: The only statuses whose items change without asking.
_UNGATED_STATUSES = frozenset({"draft", "pending", "auto-draft"})
#: The statuses of an item that the site's readers cannot see. `private` is live and
#: for the editing team only, so this is not the opposite of `LIVE_STATUSES`.
_UNREAD_STATUSES = _UNGATED_STATUSES | {"private", "trash"}
_TITLE_IN_DESCRIPTION = 80


def int_or_none(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def limit_arg(value: int | None, default: int) -> int:
    if value is None:
        return default
    if value < 1 or value > MAX_LIMIT:
        raise WordPressError(f"--limit must be between 1 and {MAX_LIMIT}.", "validation_error")
    return value


def total_header(headers, name: str) -> int | None:
    return int_or_none(headers.get(name)) if headers is not None else None


def lookup(ctx, *argv: str) -> str:
    """The command that finds out whether an ambiguous write applied.

    It names ``--site`` and ``--blog`` explicitly: run bare, it would search
    the default site and find nothing, which reads as "send it again".
    """
    scope = ["--site", ctx.record.name]
    if ctx.blog:
        scope += ["--blog", ctx.blog]
    return " ".join(shlex.quote(part) for part in (*argv, *scope))


def where(ctx) -> str:
    return f"{ctx.record.name}/{ctx.blog}" if ctx.blog else ctx.record.name


def gate(args, ctx, actions: list[str]) -> None:
    """Refuse unless confirmed, naming every gated action of this call."""
    if not actions or args.confirmed:
        return
    would = [f"would {action} on {where(ctx)}" for action in actions]
    raise WordPressError(
        "Not done: this needs the user's agreement first. " + "; ".join(would) + ". "
        "Show the user exactly this, and pass --confirmed only after they agree in "
        "the conversation.",
        "confirmation_required",
        would=would,
    )


def live_clause(status) -> str:
    """Why changing an item of this status needs agreement, or "" when it does not.

    The one rule for `update`, `delete`, `media update` and `fields edit`. An
    attachment is ``inherit`` and public, and a status this does not know, or
    that the site left out, is asked about rather than assumed private.
    """
    status = selector(status)
    if status in _UNGATED_STATUSES:
        return ""
    if status in LIVE_STATUSES:
        return f", which is live ({status})"
    return f", which is not a draft ({status or 'no status given'})"


def reaches_readers(status) -> bool:
    """Whether the site's readers can see an item of this status, or will on its date.
    A status this does not know, or that the site left out, counts as one they can."""
    return not isinstance(status, str) or status not in _UNREAD_STATUSES


def current_item(ctx, route: str, item_id: int) -> dict:
    """The item as stored, read before a write so the gate can judge and name it."""
    item, _ = ctx.client.get(f"{route}/{item_id}", params={"context": "edit"}, base=ctx.base)
    if not isinstance(item, dict):
        raise WordPressError("The site answered with something that is not a post.",
                             "bad_response")
    return item


def item_label(item: dict, type_slug: str, item_id: int) -> str:
    title = raw_text(item.get("title"))
    if len(title) > _TITLE_IN_DESCRIPTION:
        title = title[:_TITLE_IN_DESCRIPTION] + "..."
    return f'"{fence(title)}" ({type_slug} #{item_id})'


def quoted(value) -> str:
    """A value the model supplied, quoted so its edges show in a `would` line."""
    return json.dumps(value, ensure_ascii=False)


def lookup_hint(exc: WordPressError, hint: str) -> None:
    """Attach the lookup to an ambiguous write's refusal."""
    if exc.reason == "outcome_unknown":
        exc.extra["lookup"] = hint


def read_json_file(path: str, label: str, cap: int):
    """A JSON file the `EGRESS` stamp resolved, read as `read_text_file` reads."""
    try:
        return json.loads(read_text_file(path, label, cap))
    except ValueError:
        raise WordPressError(f"{label} is not valid JSON.", "validation_error") from None


def read_text_file(path: str, label: str, cap: int) -> str:
    """A UTF-8 file the `EGRESS` stamp already resolved, read without following
    a symlink swapped in since, and bounded by its own descriptor's size."""
    try:
        fd = open_resolved(path)
    except OSError as exc:
        raise WordPressError(f"Could not open {label}: {exc.strerror}.",
                             "validation_error") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise WordPressError(f"{label} is not a regular file.", "validation_error")
        if info.st_size > cap:
            raise WordPressError(f"{label} is over {cap // 1024} KiB.", "validation_error")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(cap + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > cap:
        raise WordPressError(f"{label} is over {cap // 1024} KiB.", "validation_error")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise WordPressError(f"{label} is not UTF-8 text.", "validation_error") from None
