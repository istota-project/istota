"""Reading a kept transcript, in the session log's format and in the `claude` CLI's.

Another admin reads here what one user's task did, so this leaves out what is that
user's alone. `read` starts at the first model turn: before it stands the assembled
prompt, with memories and earlier messages of the room, which nobody could tell apart
here. `for_viewer` applies the rules of the admin task page (`webui.app._load_task_events`),
and leaves the text out of a summary, which can repeat that prompt.

The file holds what a hostile page said, and can be damaged: every value is taken by its
type, and nothing raises. A line of a type this does not know is counted as unreadable.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from itertools import groupby
from typing import IO, Any

from istota.agent.events import canonical_tool_name, is_private_command
from istota.brain._steering import is_steer_frame
from istota.lib.visible_text import visible_line, visible_text
from istota.outbound.evidence import MARK, NATIVE
from istota.session.session_log_read import ReadStats, read_records

MODEL, THINKING, SUMMARY = "model", "thinking", "summary"
CALL, RESULT = "call", "result"
NOTE, STEER = "note", "steer"
CUT, UNREADABLE = "cut", "unreadable"

#: They name a job by its id, and `BashOutput` with none lists the commands
#: (`session.tools.bash_jobs`).
_JOB_TOOLS = ("BashOutput", "KillShell")
_JOB_STARTED = re.compile(r"Started background job (bg_\d+)\.")
#: The file that holds a long output (`session.tools.bash`).
_SPILLED = re.compile(r"\bbash_output_\w+\.txt\b")

MAX_ENTRY_CHARS = 200_000
PAGE_ENTRIES = 200
PAGE_BYTES = 1_000_000


@dataclass(frozen=True)
class Entry:
    line: int
    at: str | None
    kind: str
    #: The canonical tool name, of a call and a result.
    tool: str = ""
    text: str = ""
    failed: bool = False
    #: The characters this reader cut. Of a `cut` the bytes that are missing, and of an
    #: `unreadable` the lines.
    left_out: int = 0
    #: Whether the text is, or may be, the owner's alone.
    private: bool = False


def read(handle: IO[str], fmt: str, *, after: int = 0) -> Iterator[Entry]:
    """The entries of the lines past ``after``. Lines in a row that cannot be read are one
    entry, with the number of the first."""
    unread: Entry | None = None
    for entry in _entries(handle, fmt):
        if entry.kind == UNREADABLE:
            unread = entry if unread is None else replace(unread, left_out=unread.left_out + 1)
            continue
        if unread is not None and unread.line > after:
            yield unread
        unread = None
        if entry.line > after:
            yield entry
    if unread is not None and unread.line > after:
        yield unread


def for_viewer(entries: Iterable[Entry], *, owner: bool, asked: bool) -> Iterator[Entry]:
    """What a reader may see who is not the ``owner``. ``asked``: the task asked its user
    something. The question is somewhere in the model's own words, so all of those go. A
    `private` entry stays, without its text."""
    for entry in entries:
        if not owner:
            if entry.kind == STEER or (asked and entry.kind in (MODEL, THINKING)):
                continue
            if entry.private:
                entry = replace(entry, text="", left_out=0)
        yield entry


def page(
    handle: IO[str], fmt: str, *, owner: bool, asked: bool, after: int = 0,
) -> tuple[list[Entry], int | None]:
    """The next entries to show, with nothing hidden in their text, and the ``after`` of the
    page behind them, or None at the end. A page ends between two lines."""
    found: list[Entry] = []
    size = 0
    seen = for_viewer(read(handle, fmt, after=after), owner=owner, asked=asked)
    for _line, of_line in groupby(seen, key=lambda entry: entry.line):
        group = list(of_line)
        bytes_of = [len(entry.text.encode("utf-8", "replace")) for entry in group]
        if found and (len(found) + len(group) > PAGE_ENTRIES or size + sum(bytes_of) > PAGE_BYTES):
            return found, found[-1].line
        # A single line can be longer than a page.
        fits = 0
        while fits < min(len(group), PAGE_ENTRIES) and (
                fits == 0 or sum(bytes_of[:fits + 1]) <= PAGE_BYTES):
            fits += 1
        if fits < len(group):
            left_out = sum(bytes_of[fits:])
            group = [*group[:fits], Entry(group[0].line, group[0].at, CUT, left_out=left_out)]
        found.extend(map(_visible, group))
        size += sum(bytes_of[:fits])
    return found, None


def _visible(entry: Entry) -> Entry:
    return replace(
        entry, at=visible_line(entry.at) if entry.at else None, tool=visible_line(entry.tool),
        text=visible_text(entry.text))


# --- one line to its entries -----------------------------------------------------------


@dataclass
class _State:
    """What earlier lines say about a later one."""

    line: int = 0
    at: str | None = None
    #: A model turn came, so this is past the prompt.
    started: bool = False
    #: Each call so far: its tool, its arguments, and whether only the owner may read it.
    calls: dict[str, tuple[str, dict, bool]] = field(default_factory=dict)
    #: A private command may run in the background: one does, or something is missing.
    private_job: bool = False
    #: The jobs and the output files that were named, and whether they are the owner's alone.
    jobs: dict[str, bool] = field(default_factory=dict)
    files: dict[str, bool] = field(default_factory=dict)
    last_words: str = ""

    def entry(self, kind: str, text: str = "", **fields: Any) -> Entry:
        cut = text[:MAX_ENTRY_CHARS]
        return Entry(self.line, self.at, kind, text=cut, **{"left_out": len(text) - len(cut), **fields})


def _entries(handle: IO[str], fmt: str) -> Iterator[Entry]:
    stats, state = ReadStats(), _State()
    of_record = _native if fmt == NATIVE else _cli
    for record in read_records(handle, skip_malformed=False, stats=stats):
        state.line = stats.lines
        state.at = (_str(record.get("ts") or record.get("timestamp")) or None)
        if record.get("type") in (MARK, "malformed"):
            found: Iterable[Entry] = [_gap(state, record)]
        else:
            found = of_record(state, record)
        for entry in found:
            if entry.kind in (CUT, UNREADABLE):
                state.private_job = True
            if state.started or entry.kind in (CUT, UNREADABLE):
                yield entry
    if stats.partial_tail or stats.unreadable:
        state.line, state.at = stats.lines, None
        yield state.entry(UNREADABLE, left_out=1)


def _gap(state: _State, record: dict) -> Entry:
    """`evidence` left something out, or this line is broken."""
    if record.get("event") != "cut":
        return state.entry(UNREADABLE, left_out=1)
    count = record.get("bytes")
    return state.entry(CUT, left_out=count if isinstance(count, int) else 0)


def _native(state: _State, record: dict) -> Iterator[Entry]:
    """A record of `session.session_log.SessionLogWriter`."""
    kind = record.get("type")
    if kind == "message":
        message = _dict(record.get("message"))
        role = message.get("role")
        if role == "assistant":
            yield from _turn(state, message, _NATIVE_BLOCKS)
        elif role == "tool_result":
            yield _result(
                state, message.get("tool_call_id"), message, failed=message.get("is_error") is True,
                tool=canonical_tool_name(_str(message.get("tool_name"))))
        else:
            # A note is in the log twice, and its `steer` record comes first.
            text = _joined(message.get("content"))
            if text and not is_steer_frame(text):
                yield state.entry(NOTE, text)
    elif kind == "steer":
        yield state.entry(STEER, _str(record.get("text")))
    elif kind == "compaction":
        yield from _summary(state, _str(record.get("summary")))
    elif kind == "nudge":
        # Its other fields can name a command.
        yield state.entry(NOTE, f"Reminder to the model: {_str(record.get('phase'))}")
    elif kind == "error":
        yield state.entry(NOTE, f"{_str(record.get('kind'))}: {_str(record.get('message'))}")
    elif kind == "result":
        text = _str(record.get("result_text"))
        if text.strip() and text.strip() != state.last_words.strip():
            yield state.entry(MODEL, text, failed=record.get("success") is False)
    elif kind not in ("session", "context"):
        yield state.entry(UNREADABLE, left_out=1)


def _cli(state: _State, record: dict) -> Iterator[Entry]:
    """A line of the CLI that `evidence` copies. Of the attachments only what was queued for
    the model is shown, since the others are the CLI's own additions to the prompt."""
    kind = record.get("type")
    if kind == "assistant":
        yield from _turn(state, _dict(record.get("message")), _CLI_BLOCKS)
    elif kind == "user":
        content = _dict(record.get("message")).get("content")
        for block in _dicts(content):
            if block.get("type") == "tool_result":
                yield _result(
                    state, block.get("tool_use_id"), block, failed=block.get("is_error") is True)
        yield from _said(state, _joined(content), summary=record.get("isCompactSummary") is True)
    elif kind == "attachment":
        attachment = _dict(record.get("attachment"))
        if attachment.get("type") == "queued_command":
            yield from _said(state, _joined(attachment.get("prompt")))
    elif kind == "system":
        # By name: another can hold the model's own words.
        if record.get("subtype") in ("api_error", "compact_boundary", "informational", "local_command"):
            text = _str(record.get("content"))
            if text:
                yield state.entry(NOTE, text)
    else:
        yield state.entry(UNREADABLE, left_out=1)


def _said(state: _State, text: str, *, summary: bool = False) -> Iterator[Entry]:
    if summary:
        yield from _summary(state, text)
    elif text:
        yield state.entry(STEER if is_steer_frame(text) else NOTE, text)


def _summary(state: _State, text: str) -> Iterator[Entry]:
    """Always private: the prompt and every note are what it was made from."""
    if text:
        yield state.entry(SUMMARY, text, private=True)


#: For each format, its name of a call and of that call's arguments.
_NATIVE_BLOCKS = ("tool_call", "arguments")
_CLI_BLOCKS = ("tool_use", "input")


def _turn(state: _State, message: dict, names: tuple[str, str]) -> Iterator[Entry]:
    state.started = True
    call, arguments = names
    for block in _dicts(message.get("content")):
        kind = block.get("type")
        if kind == "text":
            state.last_words = _str(block.get("text"))
            if state.last_words:
                yield state.entry(MODEL, state.last_words)
        elif kind == "thinking":
            # The CLI leaves the text empty where the model gave none.
            if text := _str(block.get("thinking")):
                yield state.entry(THINKING, text)
        elif kind == call:
            tool = canonical_tool_name(_str(block.get("name")))
            given = _dict(block.get(arguments))
            text = _arguments(given)
            private = (
                (tool == "Bash" and _may_be_private(given)) or _of_private_job(state, tool, given)
                or any(state.files.get(name, state.private_job) for name in _SPILLED.findall(text)))
            if tool == "Bash" and private and (
                    given.get("run_in_background") or not isinstance(given.get("command"), str)):
                # Arguments that were cut can have asked for the background.
                state.private_job = True
            state.calls[_str(block.get("id"))] = tool, given, private
            yield state.entry(CALL, text, tool=tool, private=private)
        elif kind != "redacted_thinking":
            yield state.entry(UNREADABLE, left_out=1)


def _may_be_private(arguments: dict) -> bool:
    """The command is a private one, or is not there to ask: of a long one the session log
    keeps the start alone."""
    command = arguments.get("command")
    return not isinstance(command, str) or is_private_command(command)


def _of_private_job(state: _State, tool: str, arguments: dict) -> bool:
    """Once there may be a private job, any is one that is not known to be another."""
    return (tool in _JOB_TOOLS and state.private_job
            and state.jobs.get(_str(arguments.get("job_id")), True))


def _result(state: _State, call: Any, holder: dict, *, failed: bool, tool: str = "") -> Entry:
    """A result whose call is not there can be a private command's."""
    text = _joined(holder.get("content"))
    known = state.calls.get(_str(call))
    if known is None:
        private = tool in ("", "Bash", *_JOB_TOOLS)
    else:
        tool, arguments, private = known
        # Asked again: a later call of the same turn can have started the job it lists.
        private = private or _of_private_job(state, tool, arguments)
        started = _JOB_STARTED.match(text)
        # Any other command can print the same words.
        if started and tool == "Bash" and arguments.get("run_in_background") is True:
            state.jobs[started[1]] = state.jobs.get(started[1], False) or private
    named = _SPILLED.findall(text)
    private = private or any(state.files.get(name) for name in named)
    for name in named:
        state.files[name] = private
    return state.entry(RESULT, text, tool=tool, private=private, failed=failed)


def _arguments(given: dict) -> str:
    """One argument a line, text as it is, since a script is unreadable as JSON."""
    return "\n".join(
        f"{name}: {value if isinstance(value, str) else _json(value)}"
        for name, value in given.items())


def _json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False)
    except (ValueError, RecursionError):
        return "?"


def _joined(content: Any) -> str:
    """The text of a message or a result, with a picture as its type and size."""
    if isinstance(content, str):
        return content
    parts = []
    for block in _dicts(content):
        if block.get("type") == "text":
            parts.append(_str(block.get("text")))
        elif block.get("type") == "image":
            source = _dict(block.get("source")) or block
            parts.append(f"[{_str(source.get('media_type')) or 'image'}, {_json(source.get('bytes'))} bytes]")
    return "\n".join(part for part in parts if part)


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _dicts(value: Any) -> Iterator[dict]:
    if isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))
