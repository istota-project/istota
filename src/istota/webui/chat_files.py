"""Which paths `/chat/files` will serve, asked from both sides of the endpoint.

The endpoint lives in `webui/app.py`, but the question it answers is also asked
when a task's answer is stored: a reply embedding a `/chat/files` URL the
endpoint would refuse renders as a broken image with nothing to say why
(ISSUE-559). Both callers go through `resolve_chat_file`, so the rule the
browser meets and the rule the scheduler checks against cannot drift.
"""

from __future__ import annotations

import bisect
import html
import logging
import os
import posixpath
import re
import sqlite3
import stat
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, quote, urlsplit

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger("istota.webui.chat_files")


class ChatFileError(Exception):
    """Refusal to serve a path, carrying the status the caller should see."""

    def __init__(self, status: int, message: str, *, kind: str | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.kind = kind


def chat_file_workspace(config: "Config | None", username: str) -> Path:
    """Home root for relative paths, with no admin bypass."""
    root = config.workspace_root(username) if config else None
    if root is None:
        raise ChatFileError(
            503,
            "This deployment has no local workspace mount, so files cannot be "
            "served directly. Use a Nextcloud share link instead.",
        )
    return root


ServableRoot = tuple[str, Path, tuple[str, ...]]


def servable_roots(
    config: "Config", conn: sqlite3.Connection, username: str,
) -> list[ServableRoot]:
    """Viewer path, trusted anchor and the parts below it, per current place.

    A linked place is anchored at the workspace root with its resource's
    components as the parts (ISSUE-782), so an open walks those again with no
    link followed rather than trusting the root as it was when listed.
    """
    from istota.workspace.places import list_places, place_anchor

    return [
        (place.view_root, *place_anchor(place))
        for place in list_places(config, conn, username)
        if place.browsable and place.view_root is not None and place.root is not None
    ]


def _longest_root(roots: list[ServableRoot], scoped: str) -> ServableRoot | None:
    matching = [
        root for root in roots
        if scoped == root[0] or scoped.startswith(root[0].rstrip("/") + "/")
    ]
    return max(matching, key=lambda item: len(item[0])) if matching else None


def _locate(
    config: "Config", username: str, raw: str, roots: list[ServableRoot],
) -> tuple[str, ServableRoot | None]:
    """The workspace path ``raw`` names, and the most specific root holding it.

    A task sees its files below the workspace mount (`NEXTCLOUD_MOUNT_PATH` is
    `config.workspace_path`), so an absolute path no root holds is read once
    more without that prefix (ISSUE-1422) and then has to match a root like any
    other. As written comes first, so no workspace path changes its meaning,
    and ``..`` is collapsed before the prefix is taken off.
    """
    from istota.sandbox.confined import parts_below

    candidate = raw if raw.startswith("/") else f"/Users/{username}/{raw}"
    scoped = posixpath.normpath(candidate)
    root = _longest_root(roots, scoped)
    if root is None and raw.startswith("/"):
        below = parts_below(scoped, config.workspace_path)
        if below:
            scoped = "/" + "/".join(below)
            root = _longest_root(roots, scoped)
    return scoped, root


def resolve_chat_file(
    config: "Config | None", username: str, path: str,
    *, roots: list[ServableRoot] | None = None,
) -> Path:
    """The path `open_chat_file` would serve, for a caller that only asks.

    The answer is the open's, so the link checks and the endpoint cannot
    drift. Callers checking several links may share roots for that one check.
    """
    fd, target = open_chat_file(config, username, path, roots=roots)
    os.close(fd)
    return target


def open_chat_file(
    config: "Config | None", username: str, path: str,
    *, roots: list[ServableRoot] | None = None,
) -> tuple[int, Path]:
    """A read-only fd on the regular file a workspace path names, and its path.

    The path is matched to its most specific root, then opened by a walk from
    that root with ``O_NOFOLLOW`` at every component (ISSUE-776): the open is
    the containment check, so a link is refused wherever it points, and the
    caller serves the fd rather than opening the name again. Relative paths
    retain their home-directory meaning. Absolute viewer paths can name any
    currently readable place, also spelled below the workspace mount
    (`_locate`); no administrator bypass applies. The caller closes the fd.
    """
    from istota import db
    from istota.sandbox.confined import open_regular

    raw = (path or "").strip()
    if not raw:
        raise ChatFileError(400, "path is required")
    if "\x00" in raw:
        raise ChatFileError(400, "path is not a valid filename")

    chat_file_workspace(config, username)
    if roots is None:
        with db.get_db(config.db_path) as conn:
            roots = servable_roots(config, conn, username)
    scoped, root = _locate(config, username, raw, roots)
    if root is None:
        raise ChatFileError(403, "path is outside your workspace")
    view_root, anchor, prefix = root
    relative = scoped[len(view_root):].lstrip("/")
    parts = [*prefix, *(relative.split("/") if relative else [])]
    if not parts:
        raise ChatFileError(400, "path names the workspace itself, not a file")

    # One walk from the trusted anchor covers a linked file root, a linked
    # folder and a home path alike.
    fd = open_regular(anchor, parts)
    if fd is None:
        raise _refusal(anchor, parts)
    return fd, anchor.joinpath(*parts)


def _refusal(root: Path, parts: list[str]) -> ChatFileError:
    """Why the no-follow walk from `root` over `parts` failed.

    Only picks the status and message: it reads by name after the fact, so it
    can be wrong about a path being rewritten, and it decides nothing served.
    """
    current = root
    info = None
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = os.lstat(current)
        except (FileNotFoundError, NotADirectoryError):
            return ChatFileError(404, "file not found")
        except (OSError, ValueError):
            break
        if stat.S_ISLNK(info.st_mode):
            return ChatFileError(403, "path is a link, which is not followed", kind="link")
        if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
            return ChatFileError(404, "file not found")
    if info is not None and stat.S_ISDIR(info.st_mode):
        return ChatFileError(400, "path is a directory, not a file")
    if info is not None and not stat.S_ISREG(info.st_mode):
        return ChatFileError(400, "path is not a regular file")
    # A regular file that would not open (permissions, a disk fault), or a
    # path that changed under the walk. Logged with the name only.
    logger.warning("chat file could not be opened: %s", current.name)
    return ChatFileError(404, "file could not be read")


# A markdown link or image whose destination is the chat-files endpoint. The
# prefix before `/api/chat/files?` is left open — the web UI's base path is a
# deployment setting — but the destination has to be one unbroken token, which
# is also the only shape markdown-it reads as a destination without angle
# brackets.
_CHAT_FILE_LINK_RE = re.compile(
    r"(?P<bang>!?)\[(?P<label>[^\]\n]*)\]"
    r"\((?P<url>[^\s()]*/api/chat/files\?[^\s()]*)\)"
)

# A fixed phrase per refusal rather than the resolver's message: that one can
# quote the path, and this text lands in the user's transcript.
_REASONS = {
    400: "not a file",
    403: "outside your workspace",
    404: "file not found",
}
# Refusals sharing a status with a different cause, keyed by `ChatFileError.kind`.
_KIND_REASONS = {
    "link": "a link, which is not followed",
}


# CommonMark's backslash escape: a backslash before ASCII punctuation.
_BACKSLASH_ESCAPE_RE = re.compile(r"\\([!-/:-@\[-`{-~])")
_FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
_BACKTICK_RUN_RE = re.compile(r"`+")


def _chat_file_path(url: str) -> str | None:
    """The decoded `path` parameter of a same-origin chat-files URL, or None.

    The destination is unescaped the way markdown-it does before the browser
    sees it — backslash escapes, then entities — so a link that loads is not
    read as a different, missing file. An absolute URL answers None: the web
    client draws only its own relative prefix inline, so a link to another
    origin was never a broken image here and is not ours to judge.
    """
    url = html.unescape(_BACKSLASH_ESCAPE_RE.sub(r"\1", url))
    parts = urlsplit(url)
    if parts.scheme or parts.netloc:
        return None
    values = parse_qs(parts.query).get("path")
    if not values:
        return None
    return values[0]


def _with_workspace_path(
    config: "Config", username: str, match: re.Match, path: str,
    roots: list[ServableRoot],
) -> str:
    """A servable link, its path without the workspace mount if it had one.

    The mount can change and a stored message cannot, so what is stored is the
    workspace path. Any other spelling stays as the task wrote it.
    """
    raw = path.strip()
    scoped, _ = _locate(config, username, raw, roots)
    if not raw.startswith("/") or scoped == posixpath.normpath(raw):
        return match.group(0)
    url = match.group("url")
    fragment = urlsplit(html.unescape(_BACKSLASH_ESCAPE_RE.sub(r"\1", url))).fragment
    stored = f"{url.partition('?')[0]}?path={quote(scoped, safe='')}"
    if fragment:
        stored += "#" + quote(fragment, safe="=&%")
    return f"{match.group('bang')}[{match.group('label')}]({stored})"


def _code_spans(text: str) -> list[tuple[int, int]]:
    """Sorted, non-overlapping `(start, end)` ranges of fenced blocks and
    inline code spans, which markdown renders as text and a link inside them
    as no link at all.

    Linear in ``text`` on purpose: this runs over model output, and a lazy
    opener-to-closer regex is quadratic on many openers with no closer (the
    shape `llm_json` measured). An unclosed fence runs to the end of the text,
    as it does when rendered.
    """
    spans: list[tuple[int, int]] = []
    pos = 0
    fence: str | None = None
    fence_start = 0
    prose_start = 0
    prose: list[tuple[int, int]] = []
    for line in text.splitlines(keepends=True):
        match = _FENCE_RE.match(line)
        if fence is None:
            if match:
                prose.append((prose_start, pos))
                fence = match.group(1)
                fence_start = pos
        elif (
            match
            and match.group(1)[0] == fence[0]
            and len(match.group(1)) >= len(fence)
            and not line[match.end():].strip()
        ):
            spans.append((fence_start, pos + len(line)))
            fence = None
            prose_start = pos + len(line)
        pos += len(line)
    if fence is None:
        prose.append((prose_start, pos))
    else:
        spans.append((fence_start, pos))

    for start, end in prose:
        runs = [
            (m.start(), m.end())
            for m in _BACKTICK_RUN_RE.finditer(text, start, end)
        ]
        # Index of the next run of the same length, built right to left so
        # pairing stays linear however many runs go unclosed.
        next_same: list[int | None] = [None] * len(runs)
        last_by_len: dict[int, int] = {}
        for i in range(len(runs) - 1, -1, -1):
            length = runs[i][1] - runs[i][0]
            next_same[i] = last_by_len.get(length)
            last_by_len[length] = i
        i = 0
        while i < len(runs):
            closer = next_same[i]
            if closer is None:
                i += 1
                continue
            spans.append((runs[i][0], runs[closer][1]))
            i = closer + 1
    spans.sort()
    return spans


def _inside(spans: list[tuple[int, int]], starts: list[int], index: int) -> bool:
    at = bisect.bisect_right(starts, index) - 1
    return at >= 0 and spans[at][0] <= index < spans[at][1]


def chat_file_images(text: str) -> list[tuple[int, int, str, str]]:
    """Every `/chat/files` image in ``text`` the web client would draw.

    ``(start, end, label, path)`` per image, in order, with ``path`` the
    decoded workspace path. The same reading `check_chat_file_links` makes:
    nothing inside a fenced block or inline code, and no absolute URL. A
    surface that cannot draw a markdown image (WhatsApp) reads the model's
    embed through this rather than a second pattern. Never raises.
    """
    if not text or "/api/chat/files?" not in text:
        return []
    try:
        spans = _code_spans(text)
        starts = [start for start, _ in spans]
        found = []
        for match in _CHAT_FILE_LINK_RE.finditer(text):
            if not match.group("bang") or _inside(spans, starts, match.start()):
                continue
            path = _chat_file_path(match.group("url"))
            if path is None:
                continue
            found.append(
                (match.start(), match.end(), match.group("label").strip(), path)
            )
        return found
    except Exception:
        logger.exception("chat file image scan failed")
        return []


def check_chat_file_links(
    config: "Config", user_id: str, text: str, *, task_id: int | None = None,
) -> str:
    """Rewrite every `/chat/files` link in ``text`` the endpoint would refuse,
    and take the workspace mount off the path of one it would serve.

    A refused image becomes its alt text plus a plain `(image unavailable: …)`
    note, and a refused link its label plus `(file unavailable: …)`, so the
    reader sees what is missing instead of a broken-image icon. Each rewrite
    is logged at WARNING with the task id and the refused path, because the
    task itself finished `completed` and nothing else records it.

    Checked against ``user_id``'s workspace, which is the task owner's: a file
    only its owner can fetch is still a file that exists. Nothing is rewritten
    where the endpoint's answer is not a refusal of the file — no local
    workspace mount (the 503) — nor where the link is not one the web client
    would draw: an absolute URL, a URL with no `path`, or anything inside a
    fenced block or inline code, which renders as text. Never raises.
    """
    if not text or "/api/chat/files?" not in text:
        return text

    spans = _code_spans(text)
    starts = [start for start, _ in spans]

    def _replace(match: re.Match) -> str:
        if _inside(spans, starts, match.start()):
            return match.group(0)
        url = match.group("url")
        path = _chat_file_path(url)
        if path is None:
            return match.group(0)
        try:
            resolve_chat_file(config, user_id, path, roots=roots)
            return _with_workspace_path(config, user_id, match, path, roots)
        except ChatFileError as e:
            reason = _KIND_REASONS.get(e.kind) or _REASONS.get(e.status)
            if reason is None:
                return match.group(0)
        except Exception:
            logger.exception(
                "chat file link check failed for task %s", task_id,
            )
            return match.group(0)
        is_image = bool(match.group("bang"))
        logger.warning(
            "task %s: %s link to %r would be refused by /chat/files (%s); "
            "rewritten as unavailable",
            task_id, "image" if is_image else "file", path, reason,
        )
        label = match.group("label").strip()
        kind = "image" if is_image else "file"
        note = f"({kind} unavailable: {reason})"
        return f"{label} {note}" if label else note

    try:
        from istota import db

        chat_file_workspace(config, user_id)
        with db.get_db(config.db_path) as conn:
            roots = servable_roots(config, conn, user_id)
        return _CHAT_FILE_LINK_RE.sub(_replace, text)
    except ChatFileError:
        return text
    except Exception:
        logger.exception("chat file link check failed for task %s", task_id)
        return text
