"""Who named a destination, and whether a URL was given to the model or made up by it.

`Origins` is what one attempt knows: the user's own words, what the results of its
tools said, and what the model wrote into its calls. `load` fills it with what the
database holds about the task. The rules, in doubt never ``user``:

- ``user``: the user's own words name the host, a parent domain of it or the mail
  address, or a decision of theirs stands behind it: a grant, a credential they stored,
  a mail that was cleared.
- ``content``: outside text named it first, or the server chose it.
- ``model``: the model named it first.

Who receives a share is judged by more, and by more names: see `Origins.given_to`.

A guest's message and a correspondent's mail are outside text, and the user's grants and
credentials say nothing for a turn somebody else wrote.

Outside text gives its URLs. It is a web result, the page of a `browse` command, and what
a skill command fenced, as the proxy that ran it reports (`Origins.skill_printed`); `feeds`
and `bookmarks` give all that is in their rows. A fence in any other result gives none, since a program
of the model's can print one.

Not thread-safe: `checkpoint.Checkpoint` holds its lock around every call. Nothing here
is written anywhere, except the kinds in `kinds`, which come from a closed list.
"""

from __future__ import annotations

import ipaddress
import itertools
import json
import re
import sqlite3
from collections import deque
from collections.abc import Iterable, Iterator
from fnmatch import fnmatch
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from istota.lib.addresses import addresses_in_text
from istota.lib.text_match import says_name
from istota.lib.untrusted import split_fences
from istota.outbound import public_words
from istota.outbound.recipients import PUBLIC, UNNAMED, named
from istota.outbound.url_checks import VALUE_CHARS, Read, fold
from istota.sandbox.net_guard import normal_host

if TYPE_CHECKING:
    from istota.config import Config
    from istota.db import Task

USER = "user"
CONTENT = "content"
MODEL = "model"

#: Tools whose whole result is outside text.
WEB_TOOLS = frozenset({"WebFetch", "WebSearch"})
#: The fence labels a row may name. A command can print any label it likes, so a label
#: that is not one of ours is `_OTHER_KIND` and never its own text.
FENCE_KINDS = frozenset({
    "assignment inbox", "assignment notice", "bookmark content", "calendar feed", "contact",
    "content", "email content", "feed content", "group briefing edition", "group memory", "group value",
    "guest message", "image text", "job precheck output", "mail sender",
    "nextcloud content", "note about a mail", "parent room transcript", "pinned files",
    "purchase description", "quoted message", "relay context", "room name", "room notes",
    "room participant message", "servarr content", "shared folder", "tab titles",
    "tracker data", "transcript content", "voice transcript", "web content",
    "wordpress content",
})
_OTHER_KIND = "other"
_MAIL_KIND = "email content"
_PAGE_KIND = "web content"
_PRECHECK_KIND = "job precheck output"

#: The user's messages in the room before the turn that count as their words.
ROOM_MESSAGES = 200
#: And how many of them can ask for something public, which any "send me a link" does.
PUBLIC_MESSAGES = 10
#: Results that are not from the web, kept to look for private values, and as much page
#: text beside them. In UTF-8 bytes.
PRIVATE_BYTES = 4 * 1024 * 1024

# What a hostile result can make an attempt hold and scan. Past a limit a host is `model`
# and a URL is composed, so filling one up clears nothing.
_MAX_SCAN_CHARS = 2_000_000
_MAX_HOST_CHARS = 253
_MAX_NAMES = 50_000
_MAX_URLS = 50_000
_MAX_URL_CHARS = 8 * 1024 * 1024
_MAX_RUNS = 10_000
#: Every byte of a letter in UTF-8 but its first.
_LATER_BYTES = bytes(range(0x80, 0xC0))


# --- hosts, addresses and URLs in text --------------------------------------

_JSON_ESCAPE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|([nrtbf\"/\\]))")
_ESCAPED = {"n": "\n", "r": "\n", "t": "\t", "b": " ", "f": " ", '"': '"', "/": "/", "\\": "\\"}


def _unescaped(text: str) -> str:
    """``text`` with JSON escapes undone, twice, since a command's JSON is itself inside
    a result's. Otherwise ``\\nsite.example`` reads as ``nsite.example``."""
    for _ in range(2):
        if "\\" not in text:
            break
        text = _JSON_ESCAPE.sub(
            lambda m: chr(int(m[1], 16)) if m[1] else _ESCAPED[m[2]], text)
    return text


# Whole dotted names only: a name that goes on in either direction is another host.
_NAME = re.compile(r"(?<![\w.-])[\w-]{1,63}(?:\.[\w-]{1,63})+(?!\.?[\w-])")
_MAIL_SERVER = re.compile(r"(?<=[\w.+-])@[\w.-]+")
_URL_RUN = re.compile(r"""https?://[^\s<>"`\\\x00-\x1f]{1,8192}""", re.IGNORECASE)
_SCHEME = re.compile(r"https?://", re.IGNORECASE)
# Where a URL may end inside a run of text that has no spaces: markdown, quotes, a list.
_BREAK = re.compile(r"[)\]'|,;*]|&(?:quot|#39|lt|gt);")
_BREAKS_TRIED = 4
_TRAILING = ".,;:!?'\")]}>*_~|"
#: How many of the marks at its end may belong to a URL after all.
_ENDS_TRIED = 8


def ascii_host(name: str) -> str:
    """``name`` as a sender spells the host, or "" when it is not a host name."""
    host = normal_host(name).strip("[]")
    # Its ASCII form is never shorter, and slow to work out for a long one.
    if len(host) > _MAX_HOST_CHARS:
        return ""
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return ""
    return host if len(host) <= _MAX_HOST_CHARS else ""


def _is_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


_AUTHORITY = re.compile(r"(https?)://([^/?#]*@)?([^/?#@]*)", re.IGNORECASE)


def sent_key(url: str) -> str:
    """What two URLs have in common that send the same: scheme and host in lower case, no
    default port, ``/`` for no path. Anything else can carry something. The fragment too,
    which a page's script can read in the browser. WebFetch asks with none."""
    found = _AUTHORITY.match(url)
    if found is None:
        return url
    scheme, host = found[1].lower(), found[3].lower()
    host = host.removesuffix(":443" if scheme == "https" else ":80")
    rest = url[found.end():]
    return f"{scheme}://{found[2] or ''}{host}{'' if rest.startswith('/') else '/'}{rest}"


def url_key(url: str) -> str:
    """`sent_key` for a URL in running text, where its end and its escapes are unclear:
    ``&amp;`` and JSON escapes undone too, and no trailing punctuation. Never the key of a
    request, since punctuation can be data."""
    text = _unescaped(url.strip()).replace("&amp;", "&").rstrip(_TRAILING)
    try:
        parts = urlsplit(text)
        host, port = parts.hostname or "", parts.port
    except ValueError:
        return text
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != {"http": 80, "https": 443}.get(parts.scheme):
        host = f"{host}:{port}"
    user, at, _ = parts.netloc.rpartition("@")
    query = f"?{parts.query}" if parts.query else ""
    fragment = f"#{parts.fragment}" if parts.fragment else ""
    return f"{parts.scheme}://{user}{at}{host}{parts.path or '/'}{query}{fragment}".rstrip(_TRAILING)


def _urls_in(text: str) -> Iterator[str]:
    """Each URL in ``text``. Where its end is unclear, each reading of it."""
    found_runs = _URL_RUN.finditer(text.replace("&amp;", "&"))
    runs = dict.fromkeys(m[0] for m in itertools.islice(found_runs, _MAX_RUNS))
    for run in runs:
        yield run
        starts = [m.start() for m in _SCHEME.finditer(run)]
        for start, end in zip(starts, [*starts[1:], len(run)]):
            part = run[start:end]
            yield part
            for found in itertools.islice(_BREAK.finditer(part), _BREAKS_TRIED):
                yield part[:found.start()]
            bare = len(part.rstrip(_TRAILING))
            for end in range(bare + 1, min(len(part), bare + _ENDS_TRIED)):
                yield part[:end]


def _hosts_in(text: str) -> Iterator[str]:
    for name in set(_NAME.findall(text)):
        host = ascii_host(name)
        last = host.rpartition(".")[2]
        if last[:1].isalpha() or (last.isdigit() and _is_address(host)):
            yield host


def _as_host(name: str) -> str:
    """``name`` as a host when it is written like one, or ""."""
    return next(_hosts_in(name), "") if _NAME.fullmatch(name) else ""


# --- the user's own words ----------------------------------------------------

# A header line of a pasted or forwarded mail: its addresses are the mail's
# people, not anyone the user named.
_HEADER_LINE = re.compile(r"^\s*(?:from|to|cc|bcc|reply-to|sender)\s*:", re.IGNORECASE)


def users_words(text: str) -> str:
    """``text`` without what the user did not write.

    Fenced text is cut, then the quoted history where a mail reader cuts it
    (`threads.new_text`: an attribution line and what follows, a forward marker, ``>``
    lines), and each header-shaped line left is dropped.
    """
    from istota.transport.email.threads import new_text

    own, _fences = split_fences(text)
    kept = [line for line in new_text(own).splitlines() if not _HEADER_LINE.match(line)]
    return "\n".join(kept)


# --- what one attempt knows --------------------------------------------------


class Origins:
    """Where each host, mail address and URL of one attempt was seen first."""

    def __init__(self) -> None:
        #: The user's words, for a check that must not call them private.
        self.user_texts: list[str] = []
        #: The kinds of outside content read so far.
        self.kinds: set[str] = set()
        #: The turn is the task's own user's. A guest's or a correspondent's has no
        #: `request`, not even in a note the user sends to it.
        self.own_turn = True
        self._asked: list[str] = []
        #: What the task read, as UTF-8 and the oldest first, and whether it was from the
        #: web. A page of the browser comes back as a command's result too, which alone
        #: would make every word of it private: see `first_on_page`.
        self.texts: deque[tuple[Read, bool]] = deque()
        self._kept_bytes = {True: 0, False: 0}
        self._user_names: set[str] = set()
        self._approved: frozenset[str] = frozenset()
        # For shares: the newest of `user_texts` and the hosts in them, the action the user
        # said yes to with the hosts and addresses in it, whom they trust, and what
        # accounts are called.
        self._recent_texts: list[str] = []
        self._recent_hosts: set[str] = set()
        self._agreed = ""
        self._agreed_names: set[str] = set()
        self._own: frozenset[str] = frozenset()
        self._trusted_patterns: tuple[str, ...] = ()
        self._display_names: dict[str, str] = {}
        self._first: dict[str, str] = {}
        # Each URL, and whether it was given before the model used it.
        self._urls: dict[str, bool] = {}
        self._url_chars = 0

    def user_said(self, text: str, *, earlier: bool = False, recent: bool = True) -> None:
        """Text of the user's turn: their own words, and what they quoted or pasted.
        ``earlier`` is a message before this turn, and ``recent`` is whether it can ask for
        something public."""
        own = users_words(text)[:_MAX_SCAN_CHARS]
        if own.strip() and not earlier:
            self._asked.append(own.strip())
        words = _unescaped(own)
        self.user_texts.append(words)
        # Writing to a mailbox names no site: its server is often everybody's.
        hosts = set(_hosts_in(_MAIL_SERVER.sub(" ", words)))
        if recent:
            self._recent_texts.append(words)
            self._recent_hosts |= hosts
        self._user_names |= hosts
        self._user_names.update(addresses_in_text(words))
        for url in _urls_in(words):
            self._add_url(url, given=True)
            self._user_names.add(_host_of(url))
        self._user_names.discard("")
        self.outside(text)

    @property
    def request(self) -> str:
        """The user's own words of this turn, their notes to the running task included."""
        return "\n\n".join(self._asked) if self.own_turn else ""

    def approve(self, endpoints: Iterable[str]) -> None:
        """Exact ``host:port`` endpoints a decision of the user stands behind."""
        self._approved |= frozenset(endpoints)

    def trust(
        self, own: Iterable[str], patterns: Iterable[str] = (),
        display_names: dict[str, str] | None = None,
    ) -> None:
        """Recipients that are the user's choice whoever wrote the turn: themselves and
        the addresses they trust, with patterns as `Config.is_trusted_email_sender` reads
        them. ``display_names`` says what each ``user/<id>`` is called."""
        self._own = frozenset(own)
        self._trusted_patterns = tuple(pattern.lower() for pattern in patterns)
        self._display_names = dict(display_names or {})

    def approved(self, action: str) -> None:
        """The action the user said yes to in this task."""
        self._agreed = action
        self._agreed_names = {
            *_hosts_in(_MAIL_SERVER.sub(" ", action)), *addresses_in_text(action)}

    def outside(self, text: str) -> None:
        """Text the model read and neither it nor the user wrote."""
        self._read(_unescaped(text[:_MAX_SCAN_CHARS]), CONTENT, given=True)

    def page(self, text: str) -> None:
        """What stood on a page, from the command that read it and not from its result,
        in which a program the model ran could claim anything."""
        if text:
            self.kinds.add(_PAGE_KIND)
            self.outside(text)
            self._keep(text, on_page=True)

    def remembered(self, text: str) -> None:
        """Memory that stands in the prompt. Private like a file, and it gives no URL."""
        self._keep(text)

    def called(self, args: object) -> None:
        """The arguments of one call."""
        self._read(_unescaped("\n".join(_strings(args))[:_MAX_SCAN_CHARS]), MODEL, given=False)

    def returned(self, name: str, text: str) -> None:
        """The result of one call. Only the web's gives a URL, since a command prints
        whatever the model tells it to, a fence too."""
        if name in WEB_TOOLS:
            self.kinds.add(name)
            self.outside(text)
            self._keep(text, on_page=True)
            return
        whole = _unescaped(text[:_MAX_SCAN_CHARS])
        for label, _body in split_fences(whole)[1]:
            self.read_kind(label)
        self._read(whole, CONTENT, given=None)
        self._keep(text)

    def skill_printed(self, stdout: str, *, every_url: bool = False) -> None:
        """The output of a skill command, from the proxy that ran it and before its caller
        has it. What it fenced is outside text. Its arguments were `called` before it ran,
        as they may hold a URL that the shell put together, and that the skill, or the page
        it opens, only repeats. `every_url` is for a skill that prints what the user saved:
        its rows are outside text in every field."""
        rows, others = _printed(stdout)
        for text in rows if every_url else ():
            self._read(_unescaped(text), CONTENT, given=True)
        for text in others if every_url else itertools.chain(rows, others):
            for _label, body in split_fences(_unescaped(text))[1]:
                self._read(body, CONTENT, given=True)

    def read_kind(self, label: str) -> None:
        kind = label.strip().lower()
        self.kinds.add(kind if kind in FENCE_KINDS else _OTHER_KIND)

    def named_by(self, host: str, port: int, *, redirect: bool = False) -> str | None:
        """``user``, ``content`` or ``model``. None for a host nothing here names."""
        host = ascii_host(host)
        names = [host]
        if not _is_address(host):
            labels = host.split(".")
            names += [".".join(labels[at:]) for at in range(1, len(labels) - 1)]
        if not self._user_names.isdisjoint(names):
            return USER
        if f"{f'[{host}]' if ':' in host else host}:{port}" in self._approved:
            return USER
        return CONTENT if redirect else self._first.get(host)

    def addressed_by(self, address: str) -> str | None:
        """`named_by` for a mail address, which only the whole address names."""
        address = address.strip().lower()
        return USER if address in self._user_names else self._first.get(address)

    def given_to(self, recipient: str, names: Iterable[str] = ()) -> str | None:
        """`named_by` for who receives a share, as `outbound.recipients` spells them.
        ``names`` is what else the user may call them, and never a name that the recipient
        chose.

        Only an address can be ``content`` or ``model``: a bare name in a page proves
        nothing, so it is not looked for.
        """
        recipient, names = recipient.strip().lower(), list(names)
        if recipient == UNNAMED:
            return None
        if recipient == PUBLIC:
            texts = [*self._recent_texts, self._agreed]
            # As a word, a host would be found in another one and in a mail address.
            hosts = {host for name in names if (host := _as_host(name))}
            wanted = (
                any(public_words.asked(text) for text in texts)
                or not hosts.isdisjoint(self._recent_hosts | self._agreed_names)
                or _says(texts, (name for name in names if not _as_host(name))))
            return USER if wanted else None
        kind, slash, name = recipient.partition("/")
        is_address = not slash and "@" in recipient
        if recipient in self._own or is_address and any(
                fnmatch(recipient, pattern) for pattern in self._trusted_patterns):
            return USER
        if is_address or kind == "domain":
            whole = recipient if is_address else ascii_host(name)
            if whole in self._user_names or whole in self._agreed_names:
                return USER
        elif kind == "topic":
            return USER if _says_topic([*self.user_texts, self._agreed], name) else None
        elif slash:
            display = self._display_names.get(recipient, "")
            names += [name, display, *display.split()[:1]]
        if _says([*self.user_texts, self._agreed], names):
            return USER
        return self._first.get(recipient) if is_address else None

    def is_composed(self, url: str) -> bool:
        return not self._urls.get(sent_key(url), False)

    def given_urls(self) -> Iterator[str]:
        return (url for url, given in self._urls.items() if given)

    def _read(self, text: str, source: str, *, given: bool | None) -> None:
        """Notes what ``text`` names. ``given`` None leaves its URLs out."""
        names = itertools.chain(_hosts_in(text), addresses_in_text(text), map(_host_of, _urls_in(text)))
        for name in names:
            if len(self._first) >= _MAX_NAMES:
                break
            if name:
                self._first.setdefault(name, source)
        if given is not None:
            for url in _urls_in(text):
                self._add_url(url, given=given)

    def _add_url(self, url: str, *, given: bool) -> None:
        # Without its fragment too, since leaving that out tells nobody anything.
        bare = url.partition("#")[0]
        for key in dict.fromkeys((url_key(url), sent_key(url), url_key(bare), sent_key(bare))):
            if len(self._urls) >= _MAX_URLS or self._url_chars >= _MAX_URL_CHARS:
                return
            if key not in self._urls:
                self._urls[key] = given
                self._url_chars += len(key)

    @property
    def private_texts(self) -> list[bytes]:
        """Results that are not from the web, and memory."""
        return [text for text, on_page in self.texts if not on_page]

    def _keep(self, text: str, *, on_page: bool = False) -> None:
        # Cut, it may begin within a letter.
        kept_text = text.encode("utf-8", "surrogatepass")[-PRIVATE_BYTES:].lstrip(_LATER_BYTES)
        self.texts.append((Read(kept_text), on_page))
        self._kept_bytes[on_page] += len(self.texts[-1][0])
        # Each kind drops its own oldest, or a long page would push out what is private.
        while self._kept_bytes[on_page] > PRIVATE_BYTES:
            at = next(at for at, kept in enumerate(self.texts) if kept[1] == on_page)
            self._kept_bytes[on_page] -= len(self.texts[at][0])
            del self.texts[at]


def first_on_page(texts: Iterable[tuple[Read, bool]], value: str) -> bool:
    """Whether ``value`` stood on a page before a result had it, in any spelling unless it
    is a short one. In that order, so that a page repeating what was typed into it makes
    nothing public."""
    wanted = fold(value)
    if len(wanted) < VALUE_CHARS:
        written = value.encode("utf-8", "surrogatepass")
        return next((on_page for text, on_page in texts if written in text), False)
    return next((on_page for text, on_page in texts if wanted in text.folded), False)


def _host_of(url: str) -> str:
    try:
        return ascii_host(urlsplit(url).hostname or "")
    except ValueError:
        return ""


def _says(texts: Iterable[str], names: Iterable[str]) -> bool:
    names = list(names)
    return any(says_name(text, name) for text in texts for name in names)


_TOPIC_WORD = re.compile(r"\b(?:ntfy|topics?)\b", re.IGNORECASE)


def _says_topic(texts: Iterable[str], topic: str) -> bool:
    """Whether a text names the ntfy topic and calls it one. Whoever picks a topic can
    pick any word, so one that stands in the user's messages by itself says nothing."""
    itself = re.compile(rf"(?<!\w){re.escape(topic)}(?!\w)", re.IGNORECASE)
    return any(_TOPIC_WORD.search(itself.sub(" ", text)) for text in texts if says_name(text, topic))


def _strings(value: object) -> Iterator[str]:
    """Every text in a call's arguments."""
    waiting = [value]
    while waiting:
        item = waiting.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            waiting.extend(item.values())
        elif isinstance(item, (list, tuple)):
            waiting.extend(item)


def _printed(stdout: str) -> tuple[list[str], list[str]]:
    """The texts of a command's answer: those in its rows, and those beside them, which
    may repeat an argument in other words, as an error does.

    Decoded, so that an argument it repeats is read as `Origins.called` read it. In the
    JSON it has one more level of escapes, and a URL could end at another place.
    """
    try:
        answer = json.loads(stdout)
    except (ValueError, RecursionError):
        return [], [stdout[:_MAX_SCAN_CHARS]]
    fields = answer.values() if isinstance(answer, dict) else [answer]
    rows: list[str] = []
    others: list[str] = []
    left = _MAX_SCAN_CHARS
    for field in fields:
        for text in _strings(field):
            (others if isinstance(field, str) else rows).append(text[:left])
            left = max(0, left - len(text))
    return rows, others


# --- what the database knows about a task ------------------------------------


def load(conn: sqlite3.Connection, config: Config, task: Task) -> Origins:
    """What ``task``'s turn was asked with. Raises what the reads raise."""
    from istota import confirmations, db
    from istota.mail.support import own_addresses
    from istota.rooms import egress
    from istota.rooms.scopes import _decision_root, turn_author

    origins = Origins()
    # Of a guest's or a correspondent's turn too: only the task's own user can steer it.
    notes = [text for [text] in conn.execute(
        "SELECT text FROM task_steers WHERE task_id = ? AND user_id = ? ORDER BY seq",
        (task.id, task.user_id),
    )]
    own = own_addresses(config, task.user_id)
    user = config.users.get(task.user_id)
    trusted = db.list_trusted_senders(conn, task.user_id) if user else []
    origins.trust(
        {named("user", task.user_id), *own, *(row["sender_email"] for row in trusted)},
        user.trusted_email_senders if user else (),
        {named("user", uid): account.display_name for uid, account in config.users.items()},
    )
    if turn_author(conn, task, own_addresses=own) != "own":
        origins.own_turn = False
        for text in notes:
            origins.user_said(text)
        # A subtask's prompt was written by a model.
        if task.source_type != "subtask":
            origins.outside(task.prompt or "")
            for label, _body in split_fences(task.prompt or "")[1]:
                origins.read_kind(label)
            if task.source_type == "email":
                origins.kinds.add(_MAIL_KIND)
        return origins

    root = _decision_root(conn, task)
    for text in [*_own_texts(conn, root), *notes]:
        origins.user_said(text)
    for before, text in enumerate(_room_texts(conn, root)):
        origins.user_said(text, earlier=True, recent=before < PUBLIC_MESSAGES)
    origins.approve(egress.user_named_endpoints(conn, task.user_id))
    origins.approved(confirmations.approved_action(task) or "")
    for quoted in (root.prompt, root.reply_to_content, root.precheck_output):
        origins.outside(quoted or "")
    if root.precheck_output:
        origins.kinds.add(_PRECHECK_KIND)
    return origins


def _own_texts(conn: sqlite3.Connection, root: Task) -> list[str]:
    """What the turn itself was asked with."""
    if root.assignment_id is not None:
        from istota.assignments import charter

        return [charter.render_current(conn, root.assignment_id)]
    return [
        _typed(root.prompt or "", root.source_type == "email", root.attachments),
        root.command or ""]


def asked_for(conn: sqlite3.Connection, config: Config, task: Task) -> str | None:
    """The user's own words in the turn behind ``task``, without what they quoted. None
    when somebody else wrote the turn. Raises what the reads raise."""
    from istota.mail.support import own_addresses
    from istota.rooms.scopes import _decision_root, turn_author

    if turn_author(conn, task, own_addresses=own_addresses(config, task.user_id)) != "own":
        return None
    texts = _own_texts(conn, _decision_root(conn, task))
    return "\n".join(users_words(text) for text in texts if text)


def _room_texts(conn: sqlite3.Connection, root: Task) -> Iterator[str]:
    """The user's own messages in the room before ``root``'s, the newest first."""
    from istota import db
    from istota.rooms.scopes import canonical_token
    from istota.rooms.surfaces import room_turn_source_types

    if root.assignment_id is not None or root.scheduled_job_id is not None:
        return
    if root.source_type not in (*room_turn_source_types(), "email"):
        return
    room = canonical_token(conn, root.conversation_token)
    if room is None:
        return
    turn = db.get_turn_message_id(conn, room, root.id, role="user")
    before, limit = ("id < ?", turn) if turn is not None else ("created_at <= ?", root.created_at)
    # A row with no author is from before authors were stored, and names nobody.
    for body, surface, attachments in conn.execute(
        "SELECT body, origin_surface, attachments FROM messages WHERE room_token = ? "
        f"AND role = 'user' AND author_user_id = ? AND author_label IS NULL AND {before} "
        "ORDER BY id DESC LIMIT ?",
        (room, root.user_id, limit, ROOM_MESSAGES),
    ).fetchall():
        yield _typed(body, surface == "email", json.loads(attachments) if attachments else None)


def _typed(text: str, is_mail: bool, attachments: Iterable[str] | None) -> str:
    """The part the user typed: a mail's body, and no file name, which is somebody's
    choice of words but not a site the user named."""
    from istota.lib.attachment_names import cut_attachment_names

    if is_mail:
        from istota.mail.support import parse_email_prompt

        parsed = parse_email_prompt(text)
        if parsed is None:
            return ""
        text = parsed[1]
    return cut_attachment_names(text, attachments)
