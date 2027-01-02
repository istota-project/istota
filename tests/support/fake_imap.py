"""An IMAP server in memory, spoken to by the real ``imaplib`` and ``imap-tools``.

No socket. ``Client`` is an ``imaplib.IMAP4`` whose connection is two buffers, so
a test sees the commands as sent, and a literal, a tagged ``NO`` and a dropped
connection take the paths they take with a real server.
"""

from __future__ import annotations

import imaplib
import io
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from imap_tools import BaseMailBox
from imap_tools.imap_utf7 import utf7_decode

from istota.mail.connect import AnswerLimits, bound_answers

RECEIVED = datetime(2026, 3, 1, 10, 0, tzinfo=timezone.utc)

_QUOTED = re.compile(rb'"((?:[^"\\]|\\.)*)"')


@dataclass
class Message:
    raw: bytes
    received: datetime = RECEIVED
    # What the server says, when that is not what it has.
    size: int | None = None
    internaldate: str | None = None


@dataclass
class Folder:
    uidvalidity: int = 7
    uidnext: int = 1
    messages: dict[int, Message] = field(default_factory=dict)


class FakeImap:
    """One account. Its ``open`` stands in for ``mail.connect.open_imap``."""

    def __init__(self, *folders: str, password: str = "placeholder"):
        self.folders = {name: Folder() for name in ("INBOX", *folders)}
        self.password = password
        self.commands: list[str] = []
        self.opened: list[dict] = []
        # A command's first words to what becomes of it: "NO", "BAD", "DROP",
        # bytes sent in place of the answer, or a call that gives one of these.
        self.answers: dict[str, object] = {}
        self.unreachable: Exception | None = None

    def add(self, message, folder: str = "Newsletters", **over) -> int:
        box = self.folders[folder]
        raw = message if isinstance(message, bytes) else message.as_bytes()
        uid, box.uidnext = box.uidnext, box.uidnext + 1
        box.messages[uid] = Message(raw, **over)
        return uid

    def renumber(self, folder: str = "Newsletters", uidvalidity: int = 8) -> None:
        box = self.folders[folder]
        kept = list(box.messages.values())
        self.folders[folder] = Folder(
            uidvalidity, len(kept) + 1, {n: m for n, m in enumerate(kept, start=1)})

    def open(self, config, *, check_public=False, private_hosts=(), limits=None):
        self.opened.append({
            "host": config.imap_host, "user": config.imap_user, "check_public": check_public,
            "private_hosts": tuple(private_hosts), "timeout": config.imap_timeout,
        })
        if self.unreachable is not None:
            raise self.unreachable
        return _Box(self, limits)

    def asked(self, *words: str) -> list[str]:
        """The commands that start with any of ``words``, without their tags."""
        return [c for c in self.commands if c.startswith(words)]


class _Box(BaseMailBox):
    def __init__(self, server: FakeImap, limits: AnswerLimits | None):
        self._server, self._limits = server, limits
        super().__init__()

    def _get_mailbox_client(self) -> imaplib.IMAP4:
        return Client(self._server, self._limits)


class _Pipe(io.RawIOBase):
    def __init__(self):
        self.held = bytearray(b"* OK ready\r\n")

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        # Nothing held is the end of the connection: every answer is there at once.
        taken = self.held[:len(buffer)]
        del self.held[:len(taken)]
        buffer[:len(taken)] = taken
        return len(taken)


class Client(imaplib.IMAP4):
    def __init__(self, server: FakeImap, limits: AnswerLimits | None = None):
        self._server, self._limits = server, limits
        self._folder: Folder | None = None
        self._dropped = False
        super().__init__("imap.example.com")

    def open(self, host="", port=143, timeout=None):
        self._pipe = _Pipe()
        self.file = io.BufferedReader(self._pipe)
        if self._limits is not None:
            bound_answers(self, self._limits)

    def shutdown(self):
        self._dropped = True
        self.file.close()

    def send(self, data):
        if self._dropped:
            raise BrokenPipeError("gone")
        tag, _, line = bytes(data).strip().partition(b" ")
        self._server.commands.append(line.decode())
        answer = self._answer(line)
        if answer == "DROP":
            self._dropped = True
            return
        if isinstance(answer, str):
            answer = b"\0 " + answer.encode() + b" refused for alice at imap.example.com\r\n"
        self._pipe.held += answer.replace(b"\0", tag)

    def _answer(self, line: bytes):
        # A NUL stands for the command's tag, which no message can hold.
        said = self._server.answers
        for words, answer in said.items():
            if line.decode().startswith(words):
                if isinstance(answer, Callable):
                    answer = answer(line.decode())
                if answer is not None:
                    return answer
        verb, _, rest = line.partition(b" ")
        if verb == b"UID":
            kind, _, rest = rest.partition(b" ")
            return self._search(rest) if kind == b"SEARCH" else self._fetch(rest)
        return getattr(self, "_" + verb.decode().lower())(rest)

    def _capability(self, rest):
        return b"* CAPABILITY IMAP4rev1\r\n\0 OK done\r\n"

    def _login(self, rest):
        if _QUOTED.findall(rest)[-1].decode() != self._server.password:
            return "NO"
        return b"\0 OK signed in\r\n"

    def _logout(self, rest):
        return b"* BYE\r\n\0 OK done\r\n"

    def _examine(self, rest):
        name = utf7_decode(_QUOTED.findall(rest)[0].replace(b'\\"', b'"'))
        self._folder = self._server.folders.get(name)
        if self._folder is None:
            return "NO"
        box = self._folder
        return (
            b"* FLAGS (\\Seen)\r\n* %d EXISTS\r\n* OK [UIDVALIDITY %d] ok\r\n"
            b"* OK [UIDNEXT %d] ok\r\n" % (len(box.messages), box.uidvalidity, box.uidnext)
        ) + b"\0 OK [READ-ONLY] done\r\n"

    def _search(self, rest):
        box = self._folder
        asked = rest.decode()
        if since := re.search(r"SINCE (\S+?)\)", asked):
            day = datetime.strptime(since[1], "%d-%b-%Y").date()
            found = [uid for uid, m in box.messages.items() if m.received.date() >= day]
        else:
            first, _, last = re.search(r"UID (\d+)(:\*)?", asked)[0][4:].partition(":")
            found = [u for u in box.messages if (u >= int(first) if last else u == int(first))]
            # RFC 3501: "n:*" always names the last message, however low its uid.
            if last and not found and box.messages:
                found = [max(box.messages)]
        return b"* SEARCH " + " ".join(map(str, found)).encode() + b"\r\n\0 OK done\r\n"

    def _fetch(self, rest):
        uid, _, parts = rest.partition(b" ")
        message = self._folder.messages.get(int(uid))
        if message is None:
            return b"\0 OK done\r\n"
        size = len(message.raw) if message.size is None else message.size
        if b"BODY" in parts:
            assert b"BODY.PEEK[]" in parts, "a read that marks the message seen"
            return (b"* 1 FETCH (UID " + uid + b" FLAGS () RFC822.SIZE "
                    + str(size).encode() + b" BODY[] {" + str(len(message.raw)).encode()
                    + b"}\r\n" + message.raw + b")\r\n\0 OK done\r\n")
        when = message.internaldate or message.received.strftime("%d-%b-%Y %H:%M:%S %z")
        return (b"* 1 FETCH (UID " + uid + b" RFC822.SIZE " + str(size).encode()
                + b' INTERNALDATE "' + when.encode() + b'")\r\n\0 OK done\r\n')
