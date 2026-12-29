"""Every file under ``docker/whatsapp-baileys/`` is pinned to something.

The shape ``tests/test_devbox_vendored_lib.py`` established one directory
over, and the reason is the same: Docker cannot ``COPY`` from outside its
build context, so an image's leaves live in the context as second copies, and
a guard that names its own subjects only covers the ones its author thought of.
The list here comes from ``iterdir``, so a file added later is red until
somebody classifies it.

**Nothing here can be a byte copy.** The other end of this protocol is
TypeScript, so there is no Python file to compare against — the situation
``.claude/rules/devbox.md`` already records for ``istota_devbox_client.py``,
which is a rewrite pinned behaviourally rather than by bytes.
``baileys_protocol.py``'s own docstring says so and names this stage as the
owner of the pin.

What the pin can and cannot reach is worth being exact about, because the
gap is where a reader will assume coverage that is not there. It reaches the
**wire constants** — the protocol version, the message-type vocabulary, the
line cap, the failure-reason keys — and the **payload field names** of every
frame the sidecar sends. Both are values a disagreement shows up in with no
error message anywhere: a version mismatch is refused loudly, but a message
type spelled differently is a frame counted as malformed and dropped, a
renamed field is `BaileysProtocolError("missing jid")` counted and dropped one
layer down, and a `reason` outside the daemon's table renders as the generic
sentence for ever.

The field-name half is driven rather than compared. Pulling the object literal
out of each `link.send(MSG_X, {...})` call gives the key set the sidecar
emits; feeding that set to the matching normalizer with filler values is what
says the daemon can read it. A list of expected names here would be a third
place for the protocol to be written down, which is the thing being avoided.

It does **not** reach behaviour. Executing the sidecar needs Node and a
``node_modules`` tree, and a real Baileys connection needs a real WhatsApp
account and a phone to scan with, so neither is in the default suite and
neither can be. That is stated in ``docker/whatsapp-baileys/README.md`` and
in the module docstring of the program itself rather than left as an absence.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

from istota.lib import audio_sniff, image_sniff, video_sniff
from istota.transport.whatsapp import baileys_protocol as proto
from istota.transport.whatsapp import identity, media
from istota.transport.whatsapp import state_dir as wa_state

REPO = Path(__file__).resolve().parents[1]
SIDECAR_DIR = REPO / "docker" / "whatsapp-baileys"
PROGRAM = SIDECAR_DIR / "index.js"

#: Every file in the directory, mapped to the class in this module that pins
#: it. The value is checked — an entry naming a class that does not exist is
#: red — so silencing the coverage guard with a one-line dict entry is not a
#: thing this map lets you do. That mattered in the devbox version of this
#: file, whose first draft carried a prose reason instead and admitted
#: membership was unenforced.
_PINS = {
    "index.js": "TestTheSidecarSpeaksTheSameProtocol",
    "package.json": "TestThePinnedLibrary",
    "package-lock.json": "TestTheLockfileInstallsThePinnedLibrary",
    ".npmrc": "TestNpmWaitsBeforeTakingARelease",
    "Dockerfile": "TestTheImageCopiesWhatTheProgramNeeds",
    ".dockerignore": "TestTheImageCopiesWhatTheProgramNeeds",
    "README.md": "TestTheReadmeSaysWhatIsNotCovered",
}


#: A directory that is generated rather than vendored, and is refused on its
#: own terms below rather than classified.
_GENERATED_DIRS = {"node_modules"}


def _sidecar_entries() -> list[str]:
    """Every entry, not every file, and not every ``*.js``.

    Two widenings of the same blind spot. The devbox guard learned the first
    one level down — a Dockerfile can COPY a JSON manifest, a lockfile or a
    shell script out of here as readily as a module — and this one adds the
    second: a `lib/`, a `proto/` or a `src/` is exactly the shape the devbox
    context already has, and a guard that lists only files would never see it.
    """
    return sorted(
        entry.name for entry in SIDECAR_DIR.iterdir()
        if entry.name not in _GENERATED_DIRS
    )


def _js_const(name: str) -> str:
    """One ``const NAME = <literal>;`` from the program, as source text.

    Parsed rather than executed. Running the file needs Node and its
    dependencies; reading it needs neither, and what is being pinned is a
    literal.
    """
    match = re.search(
        rf"^const {re.escape(name)} = (.+?);$", PROGRAM.read_text(), re.MULTILINE,
    )
    assert match is not None, f"{name} is not declared in index.js"
    return match.group(1).strip()


def _js_string_const(name: str) -> str:
    raw = _js_const(name)
    assert raw.startswith("'") and raw.endswith("'"), f"{name} is not a string literal"
    return raw[1:-1]


class TestTheDirectoryIsFullyAccountedFor:
    def test_every_pin_names_a_class_that_exists(self):
        for name, class_name in _PINS.items():
            assert class_name in globals(), (
                f"_PINS claims {name} is pinned by {class_name}, which is not "
                "defined in this module"
            )

    def test_every_entry_is_pinned(self):
        unpinned = [name for name in _sidecar_entries() if name not in _PINS]
        assert unpinned == [], (
            f"{unpinned} under docker/whatsapp-baileys/ is pinned by nothing. "
            "Add it to _PINS here with a test that holds it to whatever in "
            "src/ it has to agree with — there is no byte-copy option on this "
            "side of the protocol, because the other end is Python."
        )

    def test_no_file_is_a_symlink(self):
        """A symlink passes every content comparison and fails `docker build`
        with "COPY failed: … outside the build context"."""
        for name in _sidecar_entries():
            assert not (SIDECAR_DIR / name).is_symlink(), name

    def test_no_dependency_tree_is_committed(self):
        """`npm ci` writes `node_modules` here, and committing it would put a
        few hundred megabytes and somebody else's code into a public repo."""
        assert not (SIDECAR_DIR / "node_modules").exists()


class TestNpmWaitsBeforeTakingARelease:
    def test_a_release_has_to_be_a_week_old(self):
        settings = (SIDECAR_DIR / ".npmrc").read_text().splitlines()
        assert "min-release-age=7" in settings


class TestTheSidecarSpeaksTheSameProtocol:
    """The wire constants, against `baileys_protocol.py`.

    A disagreement here is the failure mode with no error message, which is
    the argument `test_devbox_exec_protocol.py` makes for its byte comparison
    and the one available to a pin that cannot compare bytes.
    """

    def test_the_protocol_version_matches(self):
        """The one constant that fails *loudly* when it drifts — the bridge
        refuses a `hello` whose version it does not know — and therefore the
        one worth catching before a deployment does."""
        assert _js_const("PROTOCOL_VERSION") == str(proto.PROTOCOL_VERSION)

    def test_the_line_cap_matches(self):
        """Both ends cap, which is the rule the protocol module states: a cap
        only on the reader lets a writer build a frame it can never deliver."""
        assert _js_const("MAX_LINE_BYTES") == "256 * 1024"
        assert proto.MAX_LINE_BYTES == 256 * 1024

    @pytest.mark.parametrize(
        "js_name,py_name",
        [
            ("MSG_HELLO", "MSG_HELLO"),
            ("MSG_READY", "MSG_READY"),
            ("MSG_QR", "MSG_QR"),
            ("MSG_INBOUND", "MSG_INBOUND"),
            ("MSG_RECEIPT", "MSG_RECEIPT"),
            ("MSG_SEND_RESULT", "MSG_SEND_RESULT"),
            ("MSG_FATAL", "MSG_FATAL"),
            ("MSG_SEND", "MSG_SEND"),
            ("MSG_SHUTDOWN", "MSG_SHUTDOWN"),
            ("MSG_GROUP_ROSTER", "MSG_GROUP_ROSTER"),
            ("MSG_IDENTITY_CHANGED", "MSG_IDENTITY_CHANGED"),
            ("MSG_LEAVE_GROUP", "MSG_LEAVE_GROUP"),
            ("MSG_FETCH_ROSTER", "MSG_FETCH_ROSTER"),
            ("MSG_REACT", "MSG_REACT"),
            ("MSG_FETCH_MEDIA", "MSG_FETCH_MEDIA"),
            ("MSG_MEDIA_RESULT", "MSG_MEDIA_RESULT"),
        ],
    )
    def test_each_message_type_is_spelled_the_same(self, js_name, py_name):
        """A misspelled type is not refused: the bridge counts it malformed
        and drops the line, and the sidecar logs it as unexpected. Both sides
        keep running and nothing arrives."""
        assert _js_string_const(js_name) == getattr(proto, py_name)

    def test_the_message_type_vocabulary_is_complete_on_both_sides(self):
        """Membership rather than a count, so a type added to the protocol is
        red here until the sidecar knows it."""
        js_types = {
            _js_string_const(name)
            for name in re.findall(r"^const (MSG_\w+) = ", PROGRAM.read_text(),
                                   re.MULTILINE)
        }

        assert js_types == set(proto.UP_MESSAGES) | set(proto.DOWN_MESSAGES)

    def test_the_failure_reasons_are_the_daemons_own_keys(self):
        """The sidecar's own words never cross, so a `reason` is a key into
        the daemon's fixed table. One outside it renders as the generic
        sentence for ever, with nothing saying so."""
        match = re.search(
            r"const SEND_REASONS = new Set\(\[(.*?)\]\);",
            PROGRAM.read_text(), re.DOTALL,
        )
        assert match is not None
        js_reasons = set(re.findall(r"'([^']+)'", match.group(1)))

        assert js_reasons == set(proto._SEND_REASONS)

    def test_the_media_error_keys_are_the_daemons_own_keys(self):
        """`SEND_REASONS`' rule one frame over. A `media_error` outside the
        daemon's table renders as the generic sentence, so a user is told the
        image could not be fetched and nobody can say why — the diagnostic
        lost rather than the message."""
        match = re.search(
            r"const MEDIA_ERRORS = new Set\(\[(.*?)\]\);",
            PROGRAM.read_text(), re.DOTALL,
        )
        assert match is not None
        js_errors = set(re.findall(r"'([^']+)'", match.group(1)))

        assert js_errors == set(proto._MEDIA_ERRORS)

    def test_the_permanent_fatals_are_ones_the_bridge_latches(self):
        """A `fatal` reason the bridge does not recognise is only permanent if
        the sidecar also sets `permanent: true`; these are the ones it sends,
        and all are in the bridge's own set, so the latch does not depend on
        that flag surviving a refactor."""
        from istota.transport.whatsapp.baileys_bridge import _PERMANENT_FATALS

        for name in (
            "FATAL_LOGGED_OUT", "FATAL_BAD_SESSION", "FATAL_CREDENTIAL_UNREADABLE",
        ):
            assert _js_string_const(name) in _PERMANENT_FATALS

    def test_it_reads_the_two_environment_variables_the_bridge_sets(self):
        """The bridge hands the socket and the session directory through the
        environment rather than argv, so neither shows up in `ps` and the argv
        stays the operator's. A rename on either side is a sidecar that exits
        2 with no log destination to say why."""
        source = PROGRAM.read_text()
        from istota.transport.whatsapp.baileys_bridge import (
            ENV_SESSION_DIR, ENV_SOCKET,
        )

        assert f"process.env.{ENV_SOCKET}" in source
        assert f"process.env.{ENV_SESSION_DIR}" in source

    def test_it_reads_the_media_directory_the_bridge_sets(self):
        """Where a staged image is written, handed over the same way the
        other two are.

        A rename on either side used to be a sidecar that exits 2. Since
        ISSUE-508 it is a sidecar that silently derives its own path and
        stages where the daemon never reads — quieter, and still a whole
        surface's worth of photographs going nowhere, since the daemon joins
        the staged name onto its own `_media_dir`.
        """
        from istota.transport.whatsapp.baileys_bridge import ENV_MEDIA_DIR

        assert f"process.env.{ENV_MEDIA_DIR}" in PROGRAM.read_text()

    def test_the_entry_point_is_the_one_the_bridge_resolves(self):
        from istota.transport.whatsapp.baileys_bridge import SIDECAR_ENTRY

        assert (SIDECAR_DIR / SIDECAR_ENTRY).is_file()

    def test_it_writes_to_no_standard_stream(self):
        """The daemon spawns it with both on /dev/null, so anything printed is
        lost — but the rule is stronger than that and is why the log goes into
        the session directory instead: a future caller that *did* inherit
        stdio would be handed JIDs and message bodies straight into the
        journal and the admin Logs pane.

        `process.exit` is exempt and is the one channel left when there is no
        session directory to log into. So is the one fixed line
        `refuseUnmovedState` writes before anything else runs (ISSUE-1216): it
        carries no payload, and at that point the session directory must not
        be created, so there is nowhere else to say it.
        """
        source = PROGRAM.read_text()
        start = source.index("function refuseUnmovedState(")
        end = source.index("\n}\n", start)
        rest = source[:start] + source[end:]
        offenders = re.findall(r"(?:console\.\w+|process\.std(?:out|err)\.write)",
                               rest)

        assert offenders == [], offenders
        assert source[start:end].count("process.stderr.write") == 1


def _js_method(name: str) -> str:
    """The body of one method of the sidecar's `Session` class, as text."""
    source = PROGRAM.read_text()
    start = source.index(f"  {name}(")
    end = source.index("\n  }\n", start)
    return source[start:end]


def _js_body(declaration: str) -> str:
    """The body of one method, named by its **declaration** rather than its
    name.

    `_js_method` takes a bare name and finds the first match, which is two
    kinds of wrong here: it cannot see an `async` method at all, and `send`
    is declared on both `Link` and `Session` — so it silently returned the
    wrong one and an assertion about the send path passed or failed against a
    method that has nothing to do with it. Naming the declaration is
    unambiguous in both cases.
    """
    source = PROGRAM.read_text()
    start = source.index(f"  {declaration}")
    end = source.index("\n  }\n", start)
    return source[start:end]


def _js_function(name: str) -> str:
    """The body of one top-level function of the sidecar, as text."""
    source = PROGRAM.read_text()
    start = source.index(f"function {name}(")
    end = source.index("\n}\n", start)
    return source[start:end]


def _js_send_keys(message_const: str) -> set[str]:
    """The payload keys of one ``this.link.send(MSG_X, { ... })`` call.

    A brace walk rather than a regular expression: the object literals here
    hold nested calls and ternaries, and a non-greedy `{.*?}` stops at the
    first inner brace. Only top-level keys are collected, which is the level
    the daemon's normalizers read.

    **It reads the first send site and asserts there is only one.** Without
    that count the helper silently covers one of several — `MSG_READY` has two
    sites today — so a second one could carry any keys at all and every caller
    would stay green, which is the shape the `MSG_FATAL` assertion was found
    in and fixed out of. A message type that grows a second site should follow
    that assertion's pattern rather than loosening this.
    """
    source = PROGRAM.read_text()
    # `hold` is `send` with a queue behind it (ISSUE-666); both are send sites.
    markers = [f"this.link.{verb}({message_const}, {{" for verb in ("send", "hold")]
    sites = sum(source.count(marker) for marker in markers)
    assert sites == 1, f"{message_const} has {sites} send sites, not 1"
    marker = next(marker for marker in markers if marker in source)
    start = source.index(marker) + len(marker)
    depth = 1
    index = start
    while depth:
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
        index += 1
    body = source[start:index - 1]

    keys = set()
    depth = 0
    for chunk in body.split(","):
        stripped = chunk.strip()
        if depth == 0 and stripped:
            # `name: value` and ES6 shorthand `name` both count — the sidecar
            # uses both, and a scan that saw only the first missed `jid`,
            # `text` and `group`, which is three of the fields that matter
            # most.
            match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*(:|$)", stripped)
            if match:
                keys.add(match.group(1))
        depth += stripped.count("{") + stripped.count("[")
        depth -= stripped.count("}") + stripped.count("]")
    return keys


class TestTheSidecarsPayloadsAreReadable:
    """The field names, driven through the daemon's own normalizers.

    The envelope tests above pin the constants; this pins what is inside one.
    A renamed or dropped field is the quieter of the two failures — the frame
    decodes, the normalizer raises `BaileysProtocolError`, `_dispatch` counts
    it malformed and drops it, and both ends carry on with nothing arriving.

    Each case builds a payload from the keys the sidecar actually emits, fills
    them with values of the right shape, and requires the normalizer to accept
    it. The keys come from the program; the acceptance comes from the product.
    Neither side is restated here, which is what stops this becoming a third
    copy of the protocol.
    """

    @staticmethod
    def _filled(keys: set[str], values: dict) -> dict:
        missing = keys - set(values)
        assert not missing, (
            f"index.js sends {sorted(missing)}, which this case has no filler "
            "for — add one and check the normalizer reads it"
        )
        return {key: values[key] for key in keys}

    #: A text message's filler for every key the one `inbound` send site
    #: emits. One dict rather than four copies, because the four media keys
    #: ride the same send site as the text ones — `_js_send_keys` asserts
    #: there is exactly one — so every inbound case has to fill them whether
    #: or not it is about media.
    _INBOUND_TEXT = {
        "message_id": "BAE5F00D",
        "jid": "15551234567@s.whatsapp.net",
        "username": "Alice",
        "message_type": "text",
        "text": "check the backup",
        "callback_data": None,
        "reply_to_message_id": None,
        "group": False,
        "sender_jid": "",
        "sender_lid": "",
        "sender_key": "",
        "mentions_bot": False,
        "mentions": [],
        "timestamp": 1757000000,
        "media_name": None,
        "media_mime": None,
        "media_bytes": 0,
        "media_error": None,
        "unsupported_kind": None,
    }

    def test_an_inbound_payload_normalizes(self):
        keys = _js_send_keys("MSG_INBOUND")
        payload = self._filled(keys, dict(
            self._INBOUND_TEXT, sender_lid="100000000000042@lid", sender_key="a" * 64,
        ))

        event = proto.inbound_event(payload)

        assert event.from_user.jid == "15551234567@s.whatsapp.net"
        assert event.from_user.lid == "100000000000042@lid"
        assert event.from_user.key == "a" * 64
        assert event.text == "check the backup"
        assert event.media is None

    def test_the_group_flag_is_read_from_the_key_the_sidecar_sends(self):
        """The one inbound field with a *behavioural* reader rather than a
        stored one: it types the message before any identity lookup, so a
        rename does not merely drop a field, it admits a group message."""
        keys = _js_send_keys("MSG_INBOUND")
        assert "group" in keys

        payload = self._filled(keys, dict(
            self._INBOUND_TEXT, username=None, text="hello", group=True,
        ))

        assert proto.inbound_event(payload).message_type == "group"

    def test_a_group_payload_names_its_sender_and_its_mention(self):
        """Multiplayer D6: the sidecar's group keys, through the decoder.
        A renamed `sender_jid` would leave every group turn with no sender,
        which the decoder reads as an older sidecar and refuses."""
        keys = _js_send_keys("MSG_INBOUND")
        assert {"sender_jid", "sender_lid", "mentions_bot"} <= keys
        payload = self._filled(keys, dict(
            self._INBOUND_TEXT, jid="120363000000000001@g.us", group=True,
            sender_jid="15551234567@s.whatsapp.net", mentions_bot=True,
        ))

        event = proto.inbound_event(payload)

        assert event.message_type == "text"
        assert event.group is not None
        assert event.group.group_jid == "120363000000000001@g.us"
        assert event.group.mentions_bot is True
        assert event.from_user.jid == "15551234567@s.whatsapp.net"

    def test_a_group_payload_carries_its_mention_list(self):
        """ISSUE-601: the mention list crosses so the daemon can put names
        where WhatsApp put a number or a LID."""
        keys = _js_send_keys("MSG_INBOUND")
        assert "mentions" in keys
        payload = self._filled(keys, dict(
            self._INBOUND_TEXT, jid="120363000000000001@g.us", group=True,
            sender_jid="15551234567@s.whatsapp.net",
            text="@100000000000042 hi @15557654321",
            mentions=[
                {"token": "@100000000000042", "jid": "", "lid": "", "bot": True},
                {"token": "@15557654321", "jid": "15557654321@s.whatsapp.net",
                 "lid": "", "bot": False},
                {"token": "not a token", "jid": "", "lid": "", "bot": False},
            ],
        ))

        event = proto.inbound_event(payload)

        assert [(m.token, m.jid, m.bot) for m in event.group.mentions] == [
            ("@100000000000042", "", True),
            ("@15557654321", "15557654321@s.whatsapp.net", False),
        ]

    def test_a_group_roster_payload_normalizes(self):
        keys = _js_send_keys("MSG_GROUP_ROSTER")
        payload = self._filled(keys, {
            "group_jid": "120363000000000001@g.us",
            "subject": "Family",
            "participants": [{"jid": "15551234567@s.whatsapp.net", "lid": ""}],
            "added_by": "15551234567@s.whatsapp.net",
            "bot_present": True,
            "complete": True,
        })

        roster = proto.group_roster(payload)

        assert roster.subject == "Family"
        assert roster.members[0].jid == "15551234567@s.whatsapp.net"
        assert roster.added_by == "15551234567@s.whatsapp.net"

    def test_an_inbound_payload_carrying_an_image_normalizes(self):
        """The caption rides `text`, so every gate in `_dispatch_inbound`
        applies to it with no new code — and the media record is what the
        narrowed `unsupported_type` gate reads."""
        keys = _js_send_keys("MSG_INBOUND")
        payload = self._filled(keys, dict(
            self._INBOUND_TEXT,
            message_type="image",
            text="what is this?",
            media_name="0123456789abcdef0123456789abcdef.jpg",
            media_mime="image/jpeg",
            media_bytes=8192,
        ))

        event = proto.inbound_event(payload)

        assert event.message_type == "image"
        assert event.text == "what is this?"
        assert event.media is not None
        assert event.media.staged_path == "0123456789abcdef0123456789abcdef.jpg"
        assert event.media.mime_type == "image/jpeg"
        assert event.media.byte_count == 8192
        assert event.media.error is None
        # The pre-check has not run at decode; the runtime fills it.
        assert event.media.attached_for_user == ""

    def test_an_uncaptioned_image_still_carries_its_media(self):
        """`text` is null and the message is not empty — the whole reason
        `_dispatch_inbound`'s empty branch has to check media first."""
        keys = _js_send_keys("MSG_INBOUND")
        payload = self._filled(keys, dict(
            self._INBOUND_TEXT,
            message_type="image",
            text=None,
            media_name="0123456789abcdef0123456789abcdef.heic",
            media_mime="image/heic",
            media_bytes=4096,
        ))

        event = proto.inbound_event(payload)

        assert event.text is None
        assert event.media is not None

    def test_a_media_error_normalizes_to_a_reason_the_daemon_wrote(self):
        """The sidecar's key, the daemon's sentence — `_SEND_REASONS`' rule,
        and what lets the reply be "that image could not be fetched" rather
        than "that message type is not supported yet"."""
        keys = _js_send_keys("MSG_INBOUND")
        payload = self._filled(keys, dict(
            self._INBOUND_TEXT,
            message_type="image",
            text=None,
            media_error="over_the_cap",
        ))

        media = proto.inbound_event(payload).media

        assert media is not None
        assert media.error == proto._MEDIA_ERRORS["over_the_cap"]
        assert media.staged_path == ""

    @pytest.mark.parametrize(
        "name",
        ["", ".", "..", "a/b", "/abs", "../escape", "x\x00y", "nul\x00", 7],
    )
    def test_a_name_that_is_not_one_component_is_dropped(self, name):
        """`media.is_staged_name`, applied to a value a sidecar chose. The
        message survives and loses its image, because a frame this side
        cannot place must not be answered by guessing where it goes.

        **The record survives carrying a reason**, rather than going away.
        `_dispatch_inbound` reads "no record" together with the message type,
        so an `image` with none takes the unsupported reply and its caption is
        never looked at — which would make this case cost the message it says
        it keeps.
        """
        keys = _js_send_keys("MSG_INBOUND")
        payload = self._filled(keys, dict(
            self._INBOUND_TEXT, message_type="image", media_name=name,
        ))

        event = proto.inbound_event(payload)

        assert event.media is not None
        assert event.media.error == proto._UNKNOWN_MEDIA_ERROR
        assert event.media.staged_path == ""
        assert event.text == "check the backup"

    @pytest.mark.parametrize("absent", ["media_mime", "media_bytes"])
    def test_an_absent_advisory_field_does_not_cost_the_image(self, absent):
        """Both are carried for the log line and neither decides anything, so
        losing a photo over a missing label would put the strictness on the
        wrong field. The two arms used to disagree: an absent `media_mime`
        read as `""` while an absent `media_bytes` dropped the media."""
        keys = _js_send_keys("MSG_INBOUND")
        payload = self._filled(keys, dict(
            self._INBOUND_TEXT,
            message_type="image",
            media_name="0123456789abcdef0123456789abcdef.jpg",
            media_mime="image/jpeg",
            media_bytes=4096,
        ))
        del payload[absent]

        assert proto.inbound_event(payload).media is not None

    def test_a_group_message_carrying_media_keeps_it(self):
        """ISSUE-646: a group file crosses, and the staging step decides whose
        inbox it reaches."""
        keys = _js_send_keys("MSG_INBOUND")
        payload = self._filled(keys, dict(
            self._INBOUND_TEXT,
            group=True,
            jid="120363000000000001@g.us",
            sender_jid="15551234567@s.whatsapp.net",
            message_type="image",
            media_name="0123456789abcdef0123456789abcdef.jpg",
        ))

        assert proto.inbound_event(payload).media is not None

    def test_an_unsupported_kind_crosses(self):
        keys = _js_send_keys("MSG_INBOUND")
        payload = self._filled(keys, dict(
            self._INBOUND_TEXT, message_type="unsupported", text=None,
            unsupported_kind="sticker",
        ))

        assert proto.inbound_event(payload).unsupported_kind == "sticker"

    @pytest.mark.parametrize(
        "field,value",
        [
            ("media_mime", 7),
            ("media_mime", "x" * (proto.MAX_MEDIA_MIME_CHARS + 1)),
            # A log line is where this value goes, so a newline or an escape
            # off the wire forges one there.
            ("media_mime", "image/jpeg\nWARNING forged"),
            ("media_mime", "image/jpeg\x1b[31m"),
            ("media_bytes", "8192"),
            ("media_bytes", True),
            ("media_bytes", -1),
            ("media_error", 7),
            ("media_error", ""),
        ],
    )
    def test_a_malformed_media_field_costs_the_media_and_not_the_message(
        self, field, value
    ):
        """The batch rule one layer up, restated at the decoder: a media
        failure costs the media, never the message. Raising here would drop a
        caption somebody typed over a field nothing authoritative reads — and
        so, since the `unsupported_type` gate narrowed, would answering with
        no record at all: `_dispatch_inbound` reads an `image` carrying none
        as a type it cannot read with nothing attached."""
        keys = _js_send_keys("MSG_INBOUND")
        payload = self._filled(keys, dict(
            self._INBOUND_TEXT,
            message_type="image",
            media_name="0123456789abcdef0123456789abcdef.jpg",
            **{field: value},
        ))

        event = proto.inbound_event(payload)

        assert event.media is not None
        assert event.media.error == proto._UNKNOWN_MEDIA_ERROR
        assert event.media.staged_path == ""
        assert event.text == "check the backup"

    def test_a_receipt_payload_normalizes(self):
        keys = _js_send_keys("MSG_RECEIPT")
        payload = self._filled(keys, {
            "message_id": "BAE5F00D",
            "status": "delivered",
            "timestamp": 1757000000,
            "error_code": None,
        })

        event = proto.delivery_event(payload)

        assert event is not None
        assert event.status == "delivered"

    def test_every_receipt_status_the_sidecar_can_send_is_one_the_daemon_maps(self):
        """The map the daemon drops an unknown value from, against the values
        the sidecar can produce. A status this side invents is a receipt that
        vanishes."""
        source = PROGRAM.read_text()
        by_number = re.search(
            r"const RECEIPT_BY_NUMBER = \{(.*?)\};", source, re.DOTALL,
        )
        by_name = re.search(r"const RECEIPT_BY_NAME = \[(.*?)\];", source, re.DOTALL)
        assert by_number and by_name
        produced = set(re.findall(r"'([^']+)'", by_number.group(1)))
        produced |= set(re.findall(r"'([^']+)'", by_name.group(1)))
        produced.add("failed")

        assert produced <= set(proto._STATUS_MAP)

    def test_the_error_status_is_mapped_rather_than_dropped(self):
        """`proto.WebMessageInfo.Status.ERROR` is **0**, so it fell through a
        `byNumber[status] || null` and then through the caller's falsy guard —
        a handset-level failure the ledger never heard about, which is the
        class the parked-status table exists for."""
        assert "0: 'failed'" in PROGRAM.read_text().replace('"', "'")

    def test_a_send_result_payload_normalizes_both_ways(self):
        """`answer` spreads `{request_id}` over its caller's fields, so the
        two shapes are its call sites rather than one literal — and both have
        to satisfy `send_outcome`, whose `definite` bit is the ledger's
        `failed`-against-`unknown` decision."""
        source = PROGRAM.read_text()
        assert "Object.assign({ request_id: requestId }, fields)" in source
        shapes = re.findall(r"this\.answer\(requestId, \{ ([^}]*) \}\)", source)
        assert shapes, "no answer() call sites found"

        for shape in shapes:
            keys = set(re.findall(r"([A-Za-z_][A-Za-z0-9_]*):", shape))
            fillers = {
                "ok": "ok: true" in shape,
                "message_id": "BAE5F00D",
                "reason": "not_connected",
                "definite": True,
            }
            missing = keys - set(fillers)
            assert not missing, (
                f"answer() sends {sorted(missing)}, which this case has no "
                "filler for — add one and check `send_outcome` reads it"
            )
            payload = {"request_id": "a1"}
            payload.update({key: fillers[key] for key in keys})

            outcome = proto.send_outcome(payload)

            # Both shapes have to carry which one they are. A success with no
            # id and a failure read as a success are the two ways this frame
            # settles the wrong ledger row.
            assert (outcome.message_id if fillers["ok"] else None) == (
                "BAE5F00D" if fillers["ok"] else None
            )

        ok = proto.send_outcome({"request_id": "a1", "ok": True,
                                 "message_id": "BAE5F00D"})
        bad = proto.send_outcome({"request_id": "a1", "ok": False,
                                  "reason": "not_connected", "definite": True})

        assert ok.message_id == "BAE5F00D"
        assert bad.definite is True
        assert bad.safe_reason == proto._SEND_REASONS["not_connected"]

    def test_the_send_handler_reads_every_field_the_daemon_sends(self):
        """`send_payload` is the daemon's half. A field it emits and the
        sidecar never reads is a silently ignored instruction — `kind` is the
        one that matters, since ignoring it would send a service message for a
        row the ledger records as a template."""
        from istota.transport.whatsapp._types import WhatsAppSendRequest

        emitted = set(proto.send_payload("a1", WhatsAppSendRequest(
            to="15551234567@s.whatsapp.net", text="hi", kind="service",
        )))
        source = PROGRAM.read_text()

        unread = {
            key for key in emitted
            if f"payload.{key}" not in source and f"CONFIG['{key}']" not in source
        }
        # One is deliberately unread and recorded rather than filtered out of
        # the emitter. `buttons`: this adapter has no interactive object, the
        # caps say so, and the answer travels in the body.
        # `reply_to_message_id` is read since ISSUE-641, and quotes only an
        # original the sidecar still holds.
        assert unread == {"buttons"}, unread

    def test_a_qr_payload_carries_the_key_the_bridge_reads(self):
        assert _js_send_keys("MSG_QR") == {"qr"}

    def test_a_fatal_payload_carries_the_fields_the_bridge_branches_on(self):
        """`reason` and `permanent` on every frame, and `run_unrecorded` on the
        ones that report a backoff running on a guess (ISSUE-501).

        **The match is no longer line-oriented, and the count is asserted.**
        The previous version required `{ ... }` on a single line, so a frame
        wrapped across lines was invisible to it — and it kept passing while
        covering two of the four frames the program sends, which is this
        repository's recurring "a probe whose success is indistinguishable
        from a no-op". Comparing against the number of `send(MSG_FATAL` calls
        is what makes a frame the pattern cannot read a failure here rather
        than a silent omission.
        """
        source = PROGRAM.read_text()
        sends = source.count("link.send(MSG_FATAL")
        fatals = re.findall(r"MSG_FATAL, \{(.*?)\}\)", source, re.S)
        assert sends and len(fatals) == sends, (len(fatals), sends)
        for body in fatals:
            keys = set(re.findall(r"([A-Za-z_][A-Za-z0-9_]*):", body))
            assert keys in (
                {"reason", "permanent"},
                {"reason", "permanent", "run_unrecorded"},
                {"reason", "permanent", "replacements", "latched", "announce"},
                {"reason", "permanent", "status", "down_ms"},
                {"reason", "permanent", "down_ms"},
            ), keys

    def test_the_hello_frame_carries_the_version_field_the_bridge_reads(self):
        source = PROGRAM.read_text()
        assert "MSG_HELLO, { protocol_version: PROTOCOL_VERSION }" in source
        # `hello_version` is what refuses a mismatch, and it reads that key.
        assert proto.hello_version({"protocol_version": 1}) == 1


class TestTheSidecarsPureFunctions:
    """The one part of the program the default suite can **execute**.

    `loadBaileys()` is lazy, so `require('./index.js')` succeeds with no
    `node_modules` in the tree — which is what makes running its exported pure
    functions possible here at all. The alternative was a source assertion,
    and a source assertion about a lookup table is a second copy of the table.

    Skipped rather than failed without `node`: this is a Python suite, and a
    developer without a Node runtime should not see a red test about a program
    they cannot run. That is the same trade `requires_dac` takes.
    """

    @staticmethod
    def _call(expression: str) -> str:
        node = shutil.which("node")
        if node is None:
            pytest.skip("node is not installed")
        script = (
            f"const m = require({json.dumps(str(PROGRAM))});"
            f"process.stdout.write(JSON.stringify({expression}));"
        )
        result = subprocess.run(
            [node, "-e", script], capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    @pytest.mark.parametrize(
        "status,expected",
        [
            # `proto.WebMessageInfo.Status`: ERROR, PENDING, SERVER_ACK,
            # DELIVERY_ACK, READ, PLAYED.
            (0, "failed"),
            (1, None),
            (2, "sent"),
            (3, "delivered"),
            (4, "read"),
            (5, "read"),
            (99, None),
        ],
    )
    def test_each_enum_member_maps_the_way_the_ledger_needs(self, status, expected):
        """**0 is ERROR**, and dropping it is a delivery that failed and was
        never reported — the row stays `accepted` with no alert behind it.

        **1 is PENDING**, which is before the server acknowledged anything, so
        it maps to nothing: calling it `sent` advances the monotonic status
        ladder ahead of the fact.
        """
        assert self._call(f"m.receiptStatus({status})") == expected

    @pytest.mark.parametrize(
        "name,expected",
        [("error", "failed"), ("delivered", "delivered"), ("played", None)],
    )
    def test_the_name_form_agrees_with_the_numeric_one(self, name, expected):
        assert self._call(f"m.receiptStatus({json.dumps(name)})") == expected

    def test_every_status_it_can_produce_is_one_the_daemon_maps(self):
        """Driven rather than read: a status this side invents is a receipt
        the daemon drops, silently."""
        produced = {
            self._call(f"m.receiptStatus({value})")
            for value in list(range(-1, 8))
        }
        produced |= {
            self._call(f"m.receiptStatus({json.dumps(name)})")
            for name in ("sent", "delivered", "read", "failed", "error", "nonsense")
        }

        assert (produced - {None}) <= set(proto._STATUS_MAP)

    def test_every_failure_reason_it_can_produce_is_one_the_daemon_knows(self):
        """`sendFailureReason` against the daemon's fixed table. A key outside
        it renders as the generic sentence for ever, which is the diagnostic
        being lost rather than the message."""
        cases = [
            "{output: {statusCode: 401}}",
            "{output: {statusCode: 403}}",
            "{output: {statusCode: 408}}",
            "{output: {statusCode: 500}}",
            "{message: 'that number is not on whatsapp'}",
            "{}",
            "null",
        ]
        produced = {self._call(f"m.sendFailureReason({case})") for case in cases}

        assert produced <= set(proto._SEND_REASONS)

    def test_a_frame_it_builds_is_one_the_daemon_decodes(self):
        """`encode` on one side, `proto.decode` on the other, over a value
        that needs escaping. `JSON.stringify` escaping an embedded newline is
        what stops a payload forging a frame boundary, and this is the only
        place that claim is executed."""
        line = self._call(
            "m.encode('inbound', {text: 'one\\ntwo', jid: 'x@s.whatsapp.net'})"
            ".toString('utf8')"
        )

        assert line.count("\n") == 1
        assert proto.decode(line) == {
            "type": "inbound", "text": "one\ntwo", "jid": "x@s.whatsapp.net",
        }

    def test_it_refuses_a_frame_past_the_cap_rather_than_writing_it(self):
        """Both ends cap. A cap only on the reader lets a writer build a line
        it can never deliver."""
        threw = self._call(
            "(() => { try { m.encode('inbound', {text: 'x'.repeat(300000)}); "
            "return false; } catch (e) { return true; } })()"
        )

        assert threw is True


class TestTheSidecarsInboundMedia:
    """The image half, executed rather than read wherever it can be.

    Everything that decides what reaches the daemon is a pure function and is
    exported for that reason: which node counts as media, what the staged
    file is called, what suffix it wears, and — the one that matters most —
    the per-file cap, which is the *fetcher's* bound because the daemon only
    ever sees a file that already exists. `downloadMediaMessage` itself needs
    Baileys and a live account, so what is driven here is the collector the
    download feeds, and `TestTheSidecarsControlFlow` carries the source
    assertion that the download actually feeds it.
    """

    @staticmethod
    def _node() -> str:
        node = shutil.which("node")
        if node is None:
            pytest.skip("node is not installed")
        return node

    @classmethod
    def _run(cls, script: str, media_dir=None, timeout: int = 30):
        """Run a script against the program and parse what it wrote.

        `env=` replaces the whole environment, so the copy is not optional —
        without `PATH` the child cannot resolve its own interpreter's
        neighbours. The umask is forced wide for `TestTheLoggedOutBackoff`'s
        reason: `main()` does not run under `require`, so `applyPrivateUmask`
        has not, and a mode assertion in a child that inherited this suite's
        own 077 would be asserting the ambient umask rather than the program.
        """
        env = dict(os.environ)
        if media_dir is not None:
            env["ISTOTA_BAILEYS_MEDIA_DIR"] = str(media_dir)
        result = subprocess.run(
            [cls._node(), "-e", f"process.umask(0o022);{script}"],
            capture_output=True, text=True, timeout=timeout, env=env,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    @classmethod
    def _call(cls, expression: str, media_dir=None):
        return cls._run(
            f"const m = require({json.dumps(str(PROGRAM))});"
            f"process.stdout.write(JSON.stringify({expression}));",
            media_dir,
        )

    # --- what counts as media ---------------------------------------------

    @pytest.mark.parametrize(
        "content,expected",
        [
            ({"imageMessage": {"mimetype": "image/jpeg"}}, "image"),
            ({"imageMessage": {"mimetype": "image/jpeg"}, "x": 1}, "image"),
            # A voice note and a forwarded audio file are one kind: `ptt`
            # decides nothing here.
            ({"audioMessage": {"mimetype": "audio/ogg; codecs=opus",
                               "ptt": True}}, "audio"),
            ({"audioMessage": {"mimetype": "audio/mp4"}}, "audio"),
            ({"conversation": "hello"}, None),
            # Every one of these is a Non-goal, and each keeps the
            # `unsupported_type` reply it has now. A sticker is WebP and would
            # pass the sniff, which is exactly why it is excluded by message
            # type up here rather than by the sniff down there. A round video
            # note is video, not audio.
            ({"videoMessage": {"mimetype": "video/mp4"}}, None),
            # A GIF is an MP4 that plays as one (ISSUE-647); a plain video
            # keeps the unsupported reply.
            ({"videoMessage": {"mimetype": "video/mp4", "gifPlayback": True}}, "gif"),
            ({"videoMessage": {"gifPlayback": "true"}}, None),
            ({"ptvMessage": {"mimetype": "video/mp4"}}, None),
            ({"documentMessage": {"mimetype": "audio/ogg"}}, None),
            ({"stickerMessage": {"mimetype": "image/webp"}}, None),
            ({"audioMessage": 7}, None),
            ({}, None),
        ],
    )
    def test_an_image_or_an_audio_message_is_media(self, content, expected):
        found = self._call(
            f"(m.mediaPart({{message: {json.dumps(content)}}}) || {{}}).kind || null"
        )

        assert found == expected

    def test_the_node_handed_back_is_the_message_types_own(self):
        """`downloadMedia` reads the declared mimetype off the node, so the
        node must be the one under the key the kind was decided from."""
        assert self._call(
            "m.mediaPart({message: {audioMessage: {mimetype: 'audio/ogg'}}})"
        ) == {"kind": "audio", "node": {"mimetype": "audio/ogg"}}

    def test_the_sidecars_kinds_are_the_daemons_kinds(self):
        """The kind is the frame's `message_type`, and the daemon builds a
        record only for a kind it knows; one the sidecar adds alone is
        downloaded, staged and then dropped as an unexpected combination."""
        kinds = self._call("m.MEDIA_KINDS.map(([, kind]) => kind)")

        assert sorted(kinds) == sorted(media.MEDIA_KINDS)

    def test_a_message_that_is_not_one_yields_nothing(self):
        for expression in ("null", "{}", "{message: null}", "{message: 7}"):
            assert self._call(f"m.mediaPart({expression})") is None

    @pytest.mark.parametrize(
        "content,expected",
        [
            ({"imageMessage": {"caption": "what is this?"}}, "what is this?"),
            ({"imageMessage": {}}, None),
            ({"imageMessage": {"caption": 7}}, None),
            ({"conversation": "plain"}, "plain"),
            # Audio has no caption; a stray one is not read, so a voice note
            # never reaches the daemon's text gates.
            ({"audioMessage": {"ptt": True}}, None),
            ({"audioMessage": {"caption": "STOP"}}, None),
            # Deliberately not read: those types keep the unsupported reply,
            # and a caption without the bytes is a message answered about an
            # image nobody can see.
            ({"videoMessage": {"caption": "clip"}}, None),
            ({"videoMessage": {"caption": "lol", "gifPlayback": True}}, "lol"),
            ({"documentMessage": {"caption": "doc"}}, None),
        ],
    )
    def test_the_caption_is_read_for_an_image_and_for_nothing_else(
        self, content, expected
    ):
        assert self._call(
            f"m.messageText({{message: {json.dumps(content)}}})"
        ) == expected

    # --- what one inbound message becomes (ISSUE-646) ----------------------

    @pytest.mark.parametrize(
        "content,expected",
        [
            ({"conversation": "hi"}, ["text", "hi", None, None]),
            ({"imageMessage": {"caption": "cat?"}}, ["image", "cat?", "image", None]),
            ({"audioMessage": {"ptt": True}}, ["audio", None, "audio", None]),
            ({"videoMessage": {"caption": "clip"}},
             ["unsupported", "clip", None, "video"]),
            ({"videoMessage": {"gifPlayback": True, "caption": "lol"}},
             ["gif", "lol", "gif", None]),
            ({"ptvMessage": {}}, ["unsupported", None, None, "video_note"]),
            ({"stickerMessage": {}}, ["unsupported", None, None, "sticker"]),
            ({"documentMessage": {"caption": "doc"}},
             ["unsupported", "doc", None, "document"]),
            ({"documentWithCaptionMessage": {"message": {
                "documentMessage": {"caption": "wrapped"}}}},
             ["unsupported", "wrapped", None, "document"]),
            ({"locationMessage": {}}, ["unsupported", None, None, "location"]),
            ({"contactMessage": {}}, ["unsupported", None, None, "contact"]),
            ({"pollCreationMessageV3": {}}, ["unsupported", None, None, "poll"]),
            ({"somethingNewMessage": {}}, ["unsupported", None, None, None]),
            ({"videoMessage": {"caption": 7}}, ["unsupported", None, None, "video"]),
        ],
    )
    def test_one_message_becomes_one_frame_shape(self, content, expected):
        """The same answer in a group and a direct chat: the group gate moved
        to the daemon, which knows who sent it and whether the bot is asked.
        An unsupported message carries its caption, which a group records
        beside the stand-in; a direct chat answers the type and reads none."""
        found = self._call(
            "(() => { const c = m.inboundContent({message: "
            f"{json.dumps(content)}}});"
            " return [c.messageType, c.text, c.part ? c.part.kind : null,"
            " c.unsupportedKind]; })()"
        )

        assert found == expected

    def test_every_unsupported_kind_is_one_the_daemon_can_name(self):
        kinds = self._call(
            "[...new Set(m.UNSUPPORTED_KINDS.map(([, k]) => k))]"
        )

        assert set(kinds) <= set(media.UNSUPPORTED_LABELS)

    def test_the_inbound_handler_reads_the_frame_from_inbound_content(self):
        """A group branch in the handler is what dropped every group photo;
        the handler must take its type, words and file from the one function
        the cases above drive."""
        source = PROGRAM.read_text()

        assert "inboundContent(message)" in source
        assert "group ? null : mediaPart" not in source

    # --- the per-file cap --------------------------------------------------

    def test_the_cap_is_the_one_the_daemon_enforces_at_the_funnel(self):
        """Two enforcement points for one number: the sidecar aborts past it
        and `stage_to_attachment` refuses a staged file above it. A drift
        makes the second refuse what the first accepted, which is an image
        fetched, written and then silently discarded."""
        assert self._call("m.MAX_MEDIA_BYTES") == media.MAX_MEDIA_BYTES

    def test_a_download_inside_the_cap_is_collected(self):
        assert self._call(
            "(() => { const c = m.newMediaCollector();"
            " const kept = m.collectMediaChunk(c, Buffer.alloc(1024));"
            " return [kept, c.received, c.overCap]; })()"
        ) == [True, 1024, False]

    def test_a_download_past_the_cap_is_refused_and_what_it_held_dropped(self):
        """**The control for the whole fetcher-owns-the-cap rule.** Removing
        the check inside `collectMediaChunk` turns this red.

        One buffer fed repeatedly rather than a fresh one each time: the
        collector holds references, so the child's memory stays at a megabyte
        whatever the cap is.

        `overCap` and an emptied `chunks` are asserted together because
        either alone is the defect wearing a label — a collector that flags
        and keeps is a 16 MiB buffer the caller may still concatenate.
        """
        chunk_bytes = 1024 * 1024
        chunks = media.MAX_MEDIA_BYTES // chunk_bytes + 1

        assert self._call(
            f"(() => {{ const c = m.newMediaCollector();"
            f" const buf = Buffer.alloc({chunk_bytes});"
            f" let kept = true;"
            f" for (let i = 0; i < {chunks}; i++)"
            f"   kept = m.collectMediaChunk(c, buf) && kept;"
            f" return [kept, c.overCap, c.chunks.length]; }})()"
        ) == [False, True, 0]

    def test_the_boundary_byte_is_accepted_and_the_one_past_it_is_not(self):
        """A cap spelled `>=` refuses a file of exactly the permitted size,
        which is a silent refusal nobody would look for."""
        at_cap, past_cap = self._call(
            f"(() => {{ const a = m.newMediaCollector();"
            f" const b = m.newMediaCollector();"
            f" const exact = Buffer.alloc({media.MAX_MEDIA_BYTES});"
            f" const over = Buffer.alloc({media.MAX_MEDIA_BYTES + 1});"
            f" return [m.collectMediaChunk(a, exact),"
            f"         m.collectMediaChunk(b, over)]; }})()"
        )

        assert (at_cap, past_cap) == (True, False)

    # --- naming ------------------------------------------------------------

    def test_a_name_it_mints_is_one_the_daemon_will_join(self):
        """The two sides of the component rule, driven across the language
        boundary. The sidecar cannot compute `media.staged_name`'s
        fingerprint — the salt is the daemon's — so the validator is
        deliberately wider than that format, and the thing that has to hold
        is that what this mints passes it."""
        for ext in ("jpg", "png", "heic", "ogg", "m4a", "bin"):
            name = self._call(f"m.stagedMediaName({json.dumps(ext)})")

            assert media.is_staged_name(name), name
            assert name.endswith(f".{ext}")

    def test_two_names_for_one_message_do_not_collide(self):
        names = {self._call("m.stagedMediaName('jpg')") for _ in range(3)}

        assert len(names) == 3

    @pytest.mark.parametrize(
        "declared,expected",
        [
            ("image/jpeg", "jpg"),
            ("image/png", "png"),
            ("image/heic", "heic"),
            ("image/JPEG", "jpg"),
            ("image/jpeg; codecs=x", "jpg"),
            ("audio/ogg; codecs=opus", "ogg"),
            ("audio/mpeg", "mp3"),
            ("audio/mp4", "m4a"),
            ("audio/amr", "bin"),
            ("application/pdf", "bin"),
            ("../../etc/passwd", "bin"),
            ("", "bin"),
            (None, "bin"),
            (7, "bin"),
        ],
    )
    def test_the_staged_suffix_is_bounded_whatever_was_declared(
        self, declared, expected
    ):
        """The declared mimetype is attacker-influenced and the suffix is
        **advisory** — `stage_to_attachment` re-derives the inbox copy's
        suffix from its own sniff. What it still must not be is a path."""
        assert self._call(
            f"m.mediaExtension({json.dumps(declared)})"
        ) == expected

    def test_the_advisory_suffixes_are_the_ones_the_daemon_would_choose(self):
        """**Not** a claim that the sidecar's answer is trusted: nothing
        downstream reads it. What agreeing buys is that the staged stem in
        `sidecar.log` and the inbox copy's suffix match in the ordinary case,
        so the two logs can be read side by side.

        Equality rather than a subset over values, which is what this asserted
        first and which passes on an emptied table, on a deleted key, and on
        `image/jpeg` mapped to `png` — the claim is about the *mapping*, so a
        value-set check could not carry it.
        """
        assert self._call("m.MEDIA_EXTENSIONS") == {
            **image_sniff.EXTENSION_BY_MEDIA_TYPE,
            **audio_sniff.EXTENSION_BY_MEDIA_TYPE,
            **video_sniff.EXTENSION_BY_MEDIA_TYPE,
        }

    # --- the staged write --------------------------------------------------

    def test_a_staged_file_is_private_to_the_account_that_wrote_it(self, tmp_path):
        """0600 under a 0700 directory the daemon made. The child's umask is
        forced to 0022 above, so this is the program's own mode argument and
        not the ambient one — the control below says the wide mode really is
        reachable in that child."""
        written = self._call(
            "(() => { const n = m.stagedMediaName('jpg');"
            " m.writeStaged(n, Buffer.from('hello'));"
            " return n; })()",
            media_dir=tmp_path,
        )

        assert (tmp_path / written).read_bytes() == b"hello"
        assert oct((tmp_path / written).stat().st_mode & 0o777) == "0o600"

    def test_the_control_says_the_wide_mode_is_reachable(self, tmp_path):
        """Without this the assertion above passes in a child whose umask
        already forbids the wide mode, which is a test of the harness."""
        self._run(
            f"require('fs').writeFileSync({json.dumps(str(tmp_path / 'wide'))},"
            " 'x');process.stdout.write('null');",
        )

        assert oct((tmp_path / "wide").stat().st_mode & 0o777) == "0o644"

    def test_a_name_already_standing_is_refused_rather_than_written_through(
        self, tmp_path
    ):
        """`O_EXCL`, which also refuses a symlink planted at the name: with
        `O_CREAT | O_EXCL` the kernel fails on an existing symlink rather
        than following it."""
        (tmp_path / "taken.jpg").write_text("mine")
        threw = self._call(
            "(() => { try { m.writeStaged('taken.jpg', Buffer.from('x'));"
            " return false; } catch (e) { return true; } })()",
            media_dir=tmp_path,
        )

        assert threw is True
        assert (tmp_path / "taken.jpg").read_text() == "mine"

    def test_a_symlink_planted_at_the_name_is_not_followed(self, tmp_path):
        outside = tmp_path / "outside"
        outside.write_text("untouched")
        staging = tmp_path / "staging"
        staging.mkdir()
        (staging / "bait.jpg").symlink_to(outside)

        threw = self._call(
            "(() => { try { m.writeStaged('bait.jpg', Buffer.from('x'));"
            " return false; } catch (e) { return true; } })()",
            media_dir=staging,
        )

        assert threw is True
        assert outside.read_text() == "untouched"

    @pytest.mark.parametrize("name", ["../escape.jpg", "a/b.jpg", "", "."])
    def test_a_name_that_is_not_one_component_is_refused_at_the_write(
        self, tmp_path, name
    ):
        """The daemon validates the name it is *sent*; this is the other end
        of the same rule, so a bug here cannot put bytes outside the staging
        directory even before the frame is built."""
        threw = self._call(
            f"(() => {{ try {{ m.writeStaged({json.dumps(name)},"
            f" Buffer.from('x')); return false; }}"
            f" catch (e) {{ return true; }} }})()",
            media_dir=tmp_path,
        )

        assert threw is True

    # --- where an unset media directory comes from ------------------------

    @pytest.mark.parametrize(
        "session_dir,expected",
        [
            ("/srv/app/istota/data/whatsapp-baileys-session",
             "/srv/app/istota/data/whatsapp-media"),
            ("/data/db/whatsapp-baileys-session", "/data/db/whatsapp-media"),
            # A trailing separator is `dirname`'s classic trap in the
            # shell utility, where it answers the grandparent. Node's
            # `path.dirname` strips it first, so this is a pin on that
            # rather than on anything the program does about it.
            ("/data/db/whatsapp-baileys-session/", "/data/db/whatsapp-media"),
        ],
    )
    def test_the_derivation_is_the_sibling_of_the_session_directory(
        self, session_dir, expected,
    ):
        """ISSUE-508. `media.default_media_dir` and
        `baileys_bridge.default_session_dir` are both `db_path.parent`
        joined with a fixed name, so one is derivable from the other and the
        variable naming it is an override rather than a requirement."""
        got = self._call(f"m.deriveMediaDir({json.dumps(session_dir)})")

        assert got == expected

    @pytest.mark.parametrize(
        "value",
        [
            "", None, 0, ["/data/db/s"],
            # Relative, in four spellings. `path.dirname('sess')` is `'.'`, so
            # an unguarded derivation stages into the process cwd — which for
            # the Ansible unit is `WorkingDirectory={{ istota_repo_dir }}/
            # docker/whatsapp-baileys`, the checkout the update cron
            # `git reset --hard`s. Somebody's photographs would be deleted by
            # the next tick.
            "sess", ".", "..", "  ",
            # The filesystem root has no sibling: everything is inside it, so
            # `/whatsapp-media` would be a child of the session directory.
            "/",
            # A session directory already named `whatsapp-media` derives to
            # itself, which is the same violation with MEDIA_DIR == SESSION_DIR.
            "/data/db/whatsapp-media",
        ],
    )
    def test_nothing_is_derived_from_an_unusable_session_directory(self, value):
        """Empty rather than a guess, and `main()` turns it into a refusal.

        Every case here is one where a derived path would be wrong rather
        than merely unusual, so the answer has to be no answer. Both shipped
        shapes pass an absolute canonical literal, so none of these is
        reachable without a hand-edited unit.
        """
        got = self._call(f"m.deriveMediaDir({json.dumps(value)})")

        assert got == ""

    @pytest.mark.parametrize(
        "session_dir",
        ["/data/db/sess", "/data/db/.", "/data/db/sess/..", "/data/db/sess/"],
    )
    def test_the_derived_path_is_never_inside_the_session_directory(
        self, session_dir,
    ):
        """Sibling, never child — asserted against what the program returned.

        `path.dirname` alone does not give this and both reviewers proved it
        by running the program: `/data/db/.` has dirname `/data/db` and *is*
        `/data/db`, so the naive join landed inside the session directory.
        That matters because the session directory carries a full-account
        credential — `harden_session_files` narrows everything in it to 0600
        and `dir_holds_a_session` counts any file it does not recognise, so
        staged photographs there would make a media-only directory read as a
        paired session and break `restore-session`'s newest-good rule.

        The comparison is against `path.resolve(sessionDir)` rather than the
        raw string, since that is the directory the bytes actually land in.
        """
        got, resolved = self._call(
            f"[m.deriveMediaDir({json.dumps(session_dir)}),"
            f" require('path').resolve({json.dumps(session_dir)})]"
        )

        assert got, "a canonical absolute session directory must derive"
        assert got != resolved
        assert not got.startswith(resolved.rstrip("/") + "/")
        # And it really is the sibling, not merely somewhere else.
        assert got == f"{PurePosixPath(resolved).parent}/whatsapp-media"

    def test_the_derivation_agrees_with_what_the_daemon_would_have_sent(
        self, tmp_path,
    ):
        """The pin the deployment literals stop being. They asserted that
        four configuration sites agreed or the surface was down; now they
        pin the derivation against the product's own rule, which is worth
        more. Asked of `media.default_media_dir` and
        `baileys_bridge.default_session_dir` together, because the claim is
        that the two are siblings rather than that either is a given path.
        """
        from istota.transport.whatsapp.baileys_bridge import default_session_dir

        config = SimpleNamespace(
            db_path=str(tmp_path / "db" / "istota.db"),
            whatsapp=SimpleNamespace(baileys=SimpleNamespace(session_dir="")),
        )
        session_dir = default_session_dir(config)

        got = self._call(f"m.deriveMediaDir({json.dumps(str(session_dir))})")

        assert got == str(media.default_media_dir(config))


class TestTheSidecarsControlFlow:
    """Properties the static pin reaches only as source shape, and says so.

    Each of these is a guard whose absence is silent — a receipt for somebody
    else's message, a status forwarded for a chat this surface does not model,
    a `ready` that is never re-announced, a logged-out process that never
    exits, two sessions started at once. Executing them needs a live Baileys
    connection, which needs a real WhatsApp account, so what is available is
    an assertion that the guard is still written. That is a weaker claim than
    the class above and is separated from it for that reason: it catches a
    deletion and not a subtle change.
    """

    def test_receipts_are_filtered_to_our_own_sends(self):
        """The inverse of `onMessages`' filter. `messages.update` fires in
        both directions, and a receipt for an inbound message matches no
        ledger row — so the daemon parks it against whatever send is in flight
        and prunes it later as foreign traffic."""
        body = _js_method("onReceipts")

        assert "!item.key.fromMe" in body

    def test_inbound_is_filtered_to_the_chats_this_surface_models(self):
        """`status@broadcast` and `@newsletter` arrive like any other message
        and on an active account never stop, each costing a queue slot, a
        thread and a write transaction that then resolves no sender.

        The filter is `chatAddress` rather than `isForwardableJid` directly,
        because a LID chat is *translated* rather than passed through — but
        the discard is still the one gate, so it is the falsy return that is
        pinned here and `TestTheChatAddressUnderLid` that drives what it
        answers.
        """
        body = _js_body("async handleMessages(event)")

        assert "chatAddress(message.key)" in body
        assert "if (!jid)" in body
        # Ordering, not merely presence: the withhold has to sit ahead of the
        # frame, because what it is protecting is the daemon's dedup claim.
        assert (body.index("hasReadableContent(message)")
                < body.index("this.link.hold(MSG_INBOUND"))
        assert "isForwardableJid" in _js_function("chatAddress")
        assert "@s.whatsapp.net" in _js_const("USER_JID_DOMAIN")
        assert "@lid" in _js_const("LID_JID_DOMAIN")

    def test_inbound_batches_are_handled_one_at_a_time(self):
        """Fetching an image is an `await`, so handling messages
        concurrently reorders a conversation at the source — and the daemon's
        inbound worker is serial precisely because order within a
        conversation is meaning.

        The `catch` is the other half and is not tidiness: without it one
        failed batch leaves a rejected promise as the chain's tail and every
        later message is dropped for the life of the process.
        """
        body = _js_method("onMessages")

        assert "this.inbound" in body
        assert ".then(() => this.handleMessages(event))" in body
        assert ".catch(" in body

    def test_the_download_is_bounded_by_the_collector_it_feeds(self):
        """The pure-function class drives the cap; this is what says the
        download path is what drives it in the program. A collector tested in
        isolation while the real loop concatenates a stream is the
        "success indistinguishable from a no-op" shape."""
        body = _js_body("async downloadMedia(message)")

        assert "newMediaCollector()" in body
        assert "collectMediaChunk(collector, chunk)" in body
        # Streamed rather than buffered, which is what makes the cap an abort
        # instead of a measurement taken after the bytes are already here.
        assert "'stream'" in body

    def test_nothing_is_staged_once_the_cap_is_passed(self):
        """Ordering: `writeStaged` must sit behind the not-over-cap branch,
        or the cap reports a refusal about a file that is on disk."""
        body = _js_body("async downloadMedia(message)")
        assert (body.index("overCap") < body.index("writeStaged("))

    def test_an_unset_media_directory_is_derived_from_the_session_directory(
        self, tmp_path,
    ):
        """ISSUE-508. The sidecar must start against a unit that predates
        `ISTOTA_BAILEYS_MEDIA_DIR` and stage into the sibling of the session
        directory, which is exactly where the variable would have pointed it.

        This was `test_the_media_directory_is_required_at_startup`, which
        asserted the refusal. The refusal was the outage: the two-minute
        update cron ships `docker/whatsapp-baileys/` but cannot re-render the
        unit, so the new program met the old unit, exited 2 on every start,
        and `Restart=always` turned that into a loop with an empty journal —
        the log destination is inside the session directory and `log` swallows
        its own failure. A guard delivered by a deploy cannot protect the
        deploy that delivers it.

        **Driven rather than read**, for the reason the refusal test was:
        `main()` already contained `process.exit(2)` for the socket and the
        session directory, so no source assertion about that string can tell a
        program that derives from one that refuses.

        The assertion is the directory, not the exit status. With no
        `node_modules` in the checkout `loadBaileys` rejects `MODULE_NOT_FOUND`
        and the program exits 3; with one installed it stays up retrying a
        socket nothing is listening on. `mkdirSync` runs before either, so the
        directory is the one answer both environments give — and the exit
        status is asserted only as *not* 2, which is the refusal this removes.
        """
        node = shutil.which("node")
        if node is None:
            pytest.skip("node is not installed")

        # A stand-in for `{istota_home}/data`, which is what `dirname` of the
        # unit's own session literal resolves to.
        state = tmp_path / "data"
        state.mkdir()
        (state / wa_state.MOVED_MARKER).write_text("")
        env = dict(os.environ)
        env["ISTOTA_BAILEYS_SOCKET"] = str(state / "whatsapp-baileys.sock")
        env["ISTOTA_BAILEYS_SESSION_DIR"] = str(state / "whatsapp-baileys-session")
        env.pop("ISTOTA_BAILEYS_MEDIA_DIR", None)
        expected = state / media.MEDIA_DIR_NAME

        proc = subprocess.Popen(
            [node, str(PROGRAM)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if expected.is_dir() or proc.poll() is not None:
                    break
                time.sleep(0.05)

            # The discriminating assertion, and the only one that separates
            # the old refusal from the new derivation: the refusal exited
            # before `mkdirSync` and left nothing here.
            assert expected.is_dir(), (
                f"nothing staged at {expected}; the sidecar refused to run "
                "without ISTOTA_BAILEYS_MEDIA_DIR, and an old unit then takes "
                "the whole WhatsApp surface down"
            )

            # Read *after* the directory check rather than instead of it. The
            # loop breaks on the first disjunct, so `poll()` is almost always
            # still `None` here and `None != 2` would pass on its own — a
            # regression that made the directory and then exit-looped would go
            # green. Settling first is what gives the status a chance to be
            # the refusal.
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            assert proc.returncode != 2, (
                "the sidecar made the directory and then refused anyway"
            )
        finally:
            proc.kill()
            # `communicate` rather than `wait`: both pipes are open, and a
            # child that filled one would block on the write instead of
            # exiting, which surfaces as a timeout blaming the derivation.
            out, err = proc.communicate(timeout=15)

        # Rule 1, driven. The source scan in `test_it_writes_to_no_standard
        # _stream` cannot see a warning node itself emits, and this is the
        # only case in the file that runs the whole program.
        assert out == "" and err == ""

    def test_it_refuses_to_start_before_the_daemon_has_moved_the_state(
        self, tmp_path,
    ):
        """ISSUE-1216. Until the daemon has moved an old install's session
        into the WhatsApp volume, a sidecar that started would pair a fresh
        session there and the move would then refuse over it. So it exits
        first, creating nothing, with one line for `docker logs`, the only
        place an operator can read it before the session directory exists.
        """
        node = shutil.which("node")
        if node is None:
            pytest.skip("node is not installed")
        state = tmp_path / "whatsapp"
        state.mkdir()
        env = dict(os.environ)
        env["ISTOTA_BAILEYS_SOCKET"] = str(state / "whatsapp-baileys.sock")
        env["ISTOTA_BAILEYS_SESSION_DIR"] = str(state / "whatsapp-baileys-session")
        env.pop("ISTOTA_BAILEYS_MEDIA_DIR", None)

        result = subprocess.run(
            [node, str(PROGRAM)], capture_output=True, text=True, env=env,
            timeout=30,
        )

        assert result.returncode == 4, result.stderr
        assert result.stdout == ""
        assert wa_state.MOVED_MARKER in result.stderr
        assert len(result.stderr.strip().splitlines()) == 1
        assert list(state.iterdir()) == []

    def test_the_marker_it_waits_for_is_the_one_the_daemon_writes(self):
        source = PROGRAM.read_text()

        assert f"const STATE_MOVED_MARKER = '{wa_state.MOVED_MARKER}';" in source

    def test_the_socket_is_given_a_way_to_answer_a_retry(self):
        """The cache is inert unless Baileys is handed it. `getMessage`
        defaults to `async () => undefined`, so an unwired cache is exactly
        the defect with tests passing over it."""
        body = _js_body("async open_()")

        assert "getMessage:" in body
        assert "recallSent(" in body

    def test_the_send_path_remembers_what_it_sent(self):
        """And it caches the *generated* content rather than the `{ text }`
        handed in, because the generated content is what `relayMessage`
        re-encrypts on a retry."""
        body = _js_body("async send(payload)")

        assert "rememberSent(id, sent && sent.message)" in body

    def test_the_signal_keys_are_read_through_a_cache(self):
        """`useMultiFileAuthState` reads each key back off the disk, so a key
        written and immediately re-read can miss — and a session that reads as
        absent is re-established with a PreKey handshake it did not need,
        which is one of the ways the far side ends up unable to decrypt.

        Pinned as the absence of the raw form as well as the presence of the
        wrapper, since `auth: state` is what it silently reverts to."""
        body = _js_body("async open_()")

        assert "makeCacheableSignalKeyStore(state.keys" in body
        assert "auth: state," not in body

    def test_ready_is_re_announced_when_the_daemon_link_returns(self):
        """The daemon clears `ready` on every link drop and only a `ready`
        frame sets it back, while a WhatsApp session that never closed emits
        no second `open` — so without this the bridge reports `connected` and
        not `ready` for ever and pairing can never finish."""
        source = PROGRAM.read_text()

        assert "this.onReady();" in source
        assert "link.onReady = () => session.announceReady();" in source
        assert "if (this.open) {\n      this.link.send(MSG_READY, {});" in source

    def test_the_open_flag_is_cleared_only_by_a_real_close(self):
        """`connection.update` is a **partial** — it fires with no
        `connection` key at all for a QR rotation and for
        `receivedPendingNotifications` after the session opens. Clearing the
        flag above the `!== 'close'` guard marks a live session closed, so the
        next link reconnect announces nothing and the bridge is back in the
        state the flag exists to prevent.

        Ordering rather than presence, which is the one thing about this fix a
        source assertion can still say.
        """
        body = _js_method("onConnection")
        guard = body.index("if (connection !== 'close') return;")
        clear = body.index("this.open = false;")

        assert clear > guard

    def test_a_logged_out_session_exits(self):
        """Staying alive leaves a process holding the session directory with
        a dead socket, and after a re-pair it never re-runs `start()`. The
        bridge's supervisor docstring assumes the exit on the external-unit
        shape: systemd restarts it and its `ready` clears the latch.

        Followed through the call rather than scanned for within a window of
        the branch: the exit moved behind `scheduleLogoutExit` when the
        backoff went in, and a character count from `FATAL_LOGGED_OUT` is a
        bound on how much prose may sit between the two — which is a thing
        nobody editing this file would think to check.
        """
        branch = _js_method("onConnection")
        branch = branch[branch.index("reason: FATAL_LOGGED_OUT"):]

        assert "scheduleLogoutExit(" in branch
        # Both endings of the credential watch are the exit on this path.
        assert "watchCredential(delayMs, onExit, onExit, pollMs);" in _js_function(
            "scheduleLogoutExit"
        )
        watch = _js_function("watchCredential")
        assert "onDeadline();" in watch and "onChange();" in watch

    def test_starting_a_session_is_guarded_against_reentry(self):
        """Two `connection: close` events before the reconnect timer fires
        would schedule two `start()`s, and two live sockets both write the
        session directory through `creds.update` — the auth-state corruption
        the pair command refuses a whole running daemon to avoid, reached from
        inside one process."""
        source = PROGRAM.read_text()

        assert "if (this.starting || this.stopping) return;" in source
        assert "this.starting = true;" in source
        assert "const mine = () => this.sock === sock;" in source


class TestTheLoggedOutBackoff:
    """A permanent 401 must not become an unbounded run of failed logins.

    The `loggedOut` branch sends `fatal` and exits, and neither
    `MAX_START_FAILURES` nor `START_RETRY_MS` is upstream of it — those gate
    `reportStartFailure`, which covers a session that could not be
    *constructed*. So on both shipped deployment shapes the exit is answered
    by a supervisor that starts the program again at a fixed interval:
    `Restart=always` with `RestartSec=30` on the unit, Docker's own backoff
    capped at 60s on compose. Each cycle is a real websocket and a real
    authentication attempt against an account WhatsApp has already unlinked
    once, which `.claude/rules/whatsapp.md` records as the behaviour class
    the maintainers found accounts being banned for.

    The counter has to survive a process that exits, so it lives in a file
    beside `sidecar.log` — inside the same 0700 directory, holding a count and
    two timestamps and nothing else. The sleep goes *before* the exit rather
    than into the supervisor's interval, because the supervisor cannot tell
    "unlinked" from "crashed" and has to keep restarting promptly for the
    second.

    Executed rather than asserted against the source wherever it can be:
    `loadBaileys()` is lazy, so `require('./index.js')` reaches all of this
    with no `node_modules` in the tree.
    """

    @staticmethod
    def _node() -> str:
        node = shutil.which("node")
        if node is None:
            pytest.skip("node is not installed")
        return node

    @classmethod
    def _run(cls, script: str, session_dir=None, timeout: int = 30):
        """Run a script against the program and parse what it wrote.

        `env=` replaces the whole environment rather than adding to it, so the
        copy is not optional — without `PATH` the child cannot resolve its own
        interpreter's neighbours, and without the rest `node` itself behaves
        differently enough to be its own bug hunt.

        **The child's umask is deliberately wide.** `main()` does not run under
        `require`, so `applyPrivateUmask` has not, and a mode assertion in a
        child that inherited this suite's own 077 would be asserting the
        ambient umask rather than the program — which is the failure class
        `.claude/rules/testbed.md` catalogues and the class twenty lines below
        already guards against the same way.
        """
        env = dict(os.environ)
        if session_dir is not None:
            env["ISTOTA_BAILEYS_SESSION_DIR"] = str(session_dir)
            env["ISTOTA_BAILEYS_SOCKET"] = str(session_dir / "sock")
        result = subprocess.run(
            [cls._node(), "-e", f"process.umask(0o022);{script}"],
            capture_output=True, text=True, timeout=timeout, env=env,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    @classmethod
    def _call(cls, expression: str, session_dir=None):
        """Evaluate one expression against the program."""
        return cls._run(
            f"const m = require({json.dumps(str(PROGRAM))});"
            f"process.stdout.write(JSON.stringify({expression}));",
            session_dir,
        )

    # --- the ladder --------------------------------------------------------

    @pytest.mark.parametrize(
        "count,expected_ms",
        [
            # The first logout is unchanged: 500ms is the existing floor that
            # lets the `fatal` frame leave the socket before the exit, and a
            # single unlink must not become slower than it is today.
            (1, 500),
            (2, 30_000),
            (3, 300_000),
            (4, 900_000),
            (5, 1_800_000),
            (6, 3_600_000),
            # Clamped, not indexed past the end — `undefined` here would be
            # `setTimeout(fn, undefined)`, which fires immediately and turns
            # the whole backoff off at exactly the run length where it matters
            # most.
            (7, 3_600_000),
            (999, 3_600_000),
        ],
    )
    def test_the_wait_grows_with_the_run_and_then_stops_growing(
        self, count, expected_ms
    ):
        assert self._call(f"m.logoutExitDelayMs({count})") == expected_ms

    @pytest.mark.parametrize("garbage", ["0", "-3", "1.5", "'x'", "null", "NaN"])
    def test_a_count_it_cannot_read_degrades_to_todays_behaviour(self, garbage):
        """The direction matters more than the value. The count comes off a
        file inside the directory a full-account credential lives in, and the
        safe failure is the *short* wait: a longer one delays the start that
        would have worked after a re-pair, which is the one property the issue
        asked to keep."""
        assert self._call(f"m.logoutExitDelayMs({garbage})") == 500

    # --- the state file ----------------------------------------------------

    def test_a_run_of_logouts_accumulates_across_processes(self, tmp_path):
        """The point of a file rather than a field on `Session`: every one of
        these cycles is a *different process*, so in-memory state resets to
        zero on each and the backoff never leaves its first rung."""
        first = self._call("m.recordLogout('2026-09-13T00:00:00.000Z')", tmp_path)
        second = self._call("m.recordLogout('2026-09-13T00:01:00.000Z')", tmp_path)

        assert first["count"] == 1
        assert second["count"] == 2
        # `first_at` is carried rather than restamped, so the file says how
        # long the session has been unlinked and not merely when it last tried.
        assert second["first_at"] == "2026-09-13T00:00:00.000Z"
        assert second["at"] == "2026-09-13T00:01:00.000Z"

    def test_the_state_file_is_private(self, tmp_path):
        """It sits inside the 0700 credential directory, so it is as private
        as the credential beside it — and `harden_session_files` walks the
        whole directory, so a wide one would be reported as a session possibly
        readable by other accounts.

        `_run` puts the child under a deliberately wide umask, so a mode of
        0600 can only have come from the program's own `{ mode: 0o600 }`.
        """
        self._call("m.recordLogout('2026-09-13T00:00:00.000Z')", tmp_path)
        written = [p for p in tmp_path.iterdir() if p.is_file()]

        assert len(written) == 1, [p.name for p in written]
        assert written[0].stat().st_mode & 0o777 == 0o600

    def test_the_control_says_the_wide_mode_is_reachable(self, tmp_path):
        """Without the explicit mode the same write lands 0644 in the same
        child. A test asserting a mode has to be shown able to see the other
        one, or it is asserting the ambient umask — this class's own
        `applyPrivateUmask` neighbour is the precedent."""
        target = tmp_path / "logout-backoff.json"
        self._run(
            f"require('fs').writeFileSync({json.dumps(str(target))}, 'x');"
            "process.stdout.write('null');",
            tmp_path,
        )

        assert target.stat().st_mode & 0o777 == 0o644

    def test_a_session_that_opens_clears_the_run(self, tmp_path):
        """The existing `startFailures = 0` rule one level up: a session that
        opened is evidence the credential is usable, so the next unlink starts
        again from the first rung rather than from an hour."""
        self._call("m.recordLogout('2026-09-13T00:00:00.000Z')", tmp_path)
        after = self._call("(m.clearLogoutState(), m.readLogoutState())", tmp_path)

        assert after["count"] == 0
        assert not [p for p in tmp_path.iterdir() if p.is_file()]

    def test_clearing_a_run_that_was_never_recorded_is_not_an_error(self, tmp_path):
        """It runs on the `open` transition, which is the ordinary path on
        every healthy start — so the missing file is the common case rather
        than the exception."""
        assert self._call(
            "(m.clearLogoutState(), m.readLogoutState().count)", tmp_path
        ) == 0

    @pytest.mark.parametrize(
        "content",
        ["", "not json", "[]", "null", '{"count": "seven"}', '{"count": -2}'],
    )
    def test_a_file_it_cannot_read_reads_as_no_runs(self, tmp_path, content):
        """Same direction as the garbage counts above, one layer out. A
        truncated write — a full disk, a host killed mid-write — must degrade
        to today's prompt retry rather than to an hour of silence."""
        (tmp_path / "logout-backoff.json").write_text(content)

        assert self._call("m.readLogoutState().count", tmp_path) == 0

    def test_a_corrupt_file_still_advances_the_run(self, tmp_path):
        """Reading it as zero must not mean *staying* at zero: the write that
        follows is what stops the next cycle from being unbounded."""
        (tmp_path / "logout-backoff.json").write_text("not json")
        state = self._call("m.recordLogout('2026-09-13T00:00:00.000Z')", tmp_path)

        assert state["count"] == 1
        assert self._call("m.readLogoutState().count", tmp_path) == 1

    @pytest.mark.requires_dac
    def test_a_write_that_fails_keeps_the_rung_it_read(self, tmp_path):
        """`recordLogout` is read-modify-write, and the caller waits on what it
        returns. A write it cannot make must not turn that into `undefined`,
        which `setTimeout` fires immediately on — the backoff switched off by
        the one failure mode most likely to be permanent.

        The rung it keeps is the one it *read*, not the first: five recorded
        logouts and an unwritable file is still a run five long, and collapsing
        to 500ms there would make the ladder disappear exactly when the disk
        filled. What the failure costs is the next process's increment.

        The file is read-only rather than the directory, which is the
        difference that makes this test able to fail at all: directory write
        permission governs creating and removing a name, so `writeFileSync`
        over an existing file in a 0500 directory succeeds.
        """
        state_file = tmp_path / "logout-backoff.json"
        state_file.write_text('{"count": 5, "first_at": "2026-09-01T00:00:00.000Z"}')
        state_file.chmod(0o400)
        try:
            state = self._call("m.recordLogout('2026-09-13T00:00:00.000Z')", tmp_path)
        finally:
            state_file.chmod(0o600)

        assert state["count"] == 6
        # The write is what failed, so the file is untouched — which is how
        # this separates a failed write from a successful one. Without it the
        # assertion above is equally true of a write that worked.
        assert json.loads(state_file.read_text())["count"] == 5

    # --- the run that cannot be recorded -----------------------------------

    def test_a_planted_directory_no_longer_switches_the_backoff_off(self, tmp_path):
        """The both-fail case, and the one ISSUE-501 was filed for.

        `recordLogout` is read-modify-write and both halves swallow their
        errors, so where the file can be neither read nor written every cycle
        computes `0 + 1` and waits the 500ms frame-flush floor. The ladder
        never advances and the deployment is back to roughly 2,880 real logins
        a day against an account WhatsApp has already unlinked — the exact
        condition ISSUE-498 was filed to bound, reintroduced by the failure
        modes most likely to be permanent.

        Driven end to end through `logoutWaitMs(recordLogout())` rather than
        asserting on the count alone: the count *is* 1 here and correctly so,
        since one logout really has happened. What went wrong is the wait
        derived from it, so a test that stopped at the count would pass
        against the broken program.

        A planted directory rather than a chmod, so this carries no
        `requires_dac`: `EISDIR` is not a permission check, so it reproduces
        as root too — where the file-mode cases below silently skip.
        """
        (tmp_path / "logout-backoff.json").mkdir()
        waits = self._call(
            "Array.from({length: 4}, () => m.logoutWaitMs(m.recordLogout()))",
            tmp_path,
        )

        assert waits == [300_000] * 4

    def test_the_control_says_that_directory_is_what_breaks_both_halves(
        self, tmp_path
    ):
        """The negative control for the case above. An assertion about a
        fallback has to be shown able to see the ordinary ladder, or it is
        asserting a constant."""
        waits = self._call(
            "Array.from({length: 4}, () => m.logoutWaitMs(m.recordLogout()))",
            tmp_path,
        )

        assert waits == [500, 30_000, 300_000, 900_000]

    @pytest.mark.requires_dac
    def test_a_read_only_directory_with_no_file_still_backs_off(self, tmp_path):
        """On the issue's own repro list, and the case that decides the shape.

        The entry proposed discriminating the read errno — `ENOENT` being
        "genuinely the first logout of a run" and the unknowable ones meaning
        something else. That split does not cover this: the read here *is*
        `ENOENT`, because no file was ever created, and the run is pinned at
        the floor anyway because the write is what cannot land. The condition
        has to be that the state did not reach disk, which is why the write is
        consulted as well as the read.
        """
        tmp_path.chmod(0o500)
        try:
            waits = self._call(
                "Array.from({length: 3}, () => m.logoutWaitMs(m.recordLogout()))",
                tmp_path,
            )
        finally:
            tmp_path.chmod(0o700)

        assert waits == [300_000] * 3

    @pytest.mark.requires_dac
    def test_an_unreadable_file_that_can_be_rewritten_still_backs_off(
        self, tmp_path
    ):
        """The other half of the same correction, in the opposite direction.

        Here the write lands on every cycle and the read never does, so the
        file is rewritten to `count: 1` for ever. The entry's shape asked for
        the read to be unknowable *and* the write to fail; this satisfies only
        the first and is just as unbounded, which is why the two conditions
        are a union rather than a conjunction.

        `writeFileSync`'s `mode` applies only to a file it creates, so the
        0200 survives its own rewrite and the next cycle reads it just as
        badly — which is what makes this permanent rather than one cycle.
        """
        state_file = tmp_path / "logout-backoff.json"
        state_file.write_text('{"count": 4}')
        state_file.chmod(0o200)
        try:
            waits = self._call(
                "Array.from({length: 3}, () => m.logoutWaitMs(m.recordLogout()))",
                tmp_path,
            )
        finally:
            state_file.chmod(0o600)

        assert waits == [300_000] * 3

    def test_the_healthy_first_logout_is_still_the_short_wait(self, tmp_path):
        """The property the fallback must not cost. A missing file with a
        writable directory is the common, healthy path — the first logout of a
        run — and 500ms there is the frame-flush floor rather than a rung.
        Making that slower would delay every single unlink in order to protect
        the rare broken deployment."""
        assert self._call("m.logoutWaitMs(m.recordLogout())", tmp_path) == 500

    @pytest.mark.requires_dac
    def test_a_failed_write_never_shortens_the_rung_it_read(self, tmp_path):
        """The fallback is a floor under the ladder, not a replacement for it.

        Five recorded logouts and an unwritable file is still a run five long,
        and `test_a_write_that_fails_keeps_the_rung_it_read` above is what says
        the count survives. This says the *wait* does too: taking the fallback
        rung unconditionally whenever the write failed would cut an hour to
        five minutes at exactly the run length where the wait matters most,
        which is the direction this whole mechanism must not fail in.
        """
        state_file = tmp_path / "logout-backoff.json"
        state_file.write_text('{"count": 5, "first_at": "2026-09-01T00:00:00.000Z"}')
        state_file.chmod(0o400)
        try:
            wait = self._call("m.logoutWaitMs(m.recordLogout())", tmp_path)
        finally:
            state_file.chmod(0o600)

        assert wait == 3_600_000

    def test_a_corrupt_file_the_program_can_rewrite_keeps_the_short_wait(
        self, tmp_path
    ):
        """A truncated write — a host killed mid-write, a full disk since
        cleared — is a *content* failure on a file the program can still
        replace, so the next cycle reads the count it just wrote and the
        ladder climbs from the floor. That is ISSUE-498's stated direction and
        the fallback must not quietly take it over: the run genuinely is one
        long here."""
        (tmp_path / "logout-backoff.json").write_text("not json")
        waits = self._call(
            "Array.from({length: 3}, () => m.logoutWaitMs(m.recordLogout()))",
            tmp_path,
        )

        assert waits == [500, 30_000, 300_000]

    def test_the_fallback_rung_is_taken_from_the_ladder(self):
        """Never a literal. The rung is the ladder's own entry, so a change to
        the ladder moves the fallback with it rather than leaving a number here
        that used to be mid-ladder."""
        assert self._call(
            "m.logoutWaitMs({count: 1, unrecorded: true})"
        ) == self._call("m.logoutExitDelayMs(m.LOGOUT_UNKNOWN_RUN)")

    @pytest.mark.requires_dac
    def test_the_marker_never_reaches_the_file(self, tmp_path):
        """It is a fact about this process's filesystem rather than about the
        run, so a deployment that recovers must not read a stale one back.

        The unreadable-file case is the discriminating one: it is the only
        shape where the marker is set *and* the write lands, so it is the only
        place a marker set a statement too early could be serialized.
        """
        state_file = tmp_path / "logout-backoff.json"
        state_file.write_text('{"count": 4}')
        state_file.chmod(0o200)
        try:
            self._call("m.recordLogout('2026-09-13T00:00:00.000Z')", tmp_path)
        finally:
            state_file.chmod(0o600)
        written = json.loads(state_file.read_text())

        assert set(written) == {"count", "first_at", "at"}, written

    # --- the credential stamp ----------------------------------------------

    def test_the_stamp_changes_when_the_credential_is_replaced(self, tmp_path):
        """What ends the wait early. A re-pair replaces `creds.json`, and from
        that moment the next login is no longer the doomed one the backoff
        exists to space out — so holding a working session down for the rest
        of an hour is the opposite of what the wait is for.

        mtime and size rather than the contents: this is a full-account
        credential, and a fingerprint that never reads it cannot leak it.
        """
        creds = tmp_path / "creds.json"
        creds.write_text('{"me": 1}')
        before = self._call("m.credentialStamp()", tmp_path)
        # A distinct size, so the assertion does not rest on filesystem mtime
        # granularity — coarse enough on some filesystems that two writes in
        # one test share a timestamp.
        creds.write_text('{"me": 2, "paired": "again"}')

        assert self._call("m.credentialStamp()", tmp_path) != before

    def test_the_stamp_is_stable_while_nothing_touches_the_credential(self, tmp_path):
        """The control. A stamp that changed on its own would exit every
        process at the first poll and leave the backoff unreachable — which
        looks exactly like the bug being fixed."""
        (tmp_path / "creds.json").write_text('{"me": 1}')

        assert (self._call("m.credentialStamp()", tmp_path)
                == self._call("m.credentialStamp()", tmp_path))

    def test_a_credential_that_is_removed_ends_the_wait_too(self, tmp_path):
        """The documented remedy for this state is to move the session
        directory aside, and ISSUE-496's `--reset` is the same primitive. Both
        are evidence the next start is not the doomed one, so both end the
        wait — and an absent credential must not read the same as a present
        one, which is what a bare `try`/`catch` returning a constant would do.
        """
        creds = tmp_path / "creds.json"
        creds.write_text('{"me": 1}')
        present = self._call("m.credentialStamp()", tmp_path)
        creds.unlink()

        assert self._call("m.credentialStamp()", tmp_path) != present

    # --- the wiring --------------------------------------------------------

    def test_the_run_is_recorded_before_the_process_sleeps(self):
        """A `systemctl restart` or a SIGTERM during a half-hour wait must not
        lose the increment — otherwise the operator's own intervention resets
        the ladder to its first rung and the loop is unbounded again."""
        body = _js_method("onConnection")

        assert body.index("recordLogout(") < body.index("scheduleLogoutExit(")

    def test_the_fatal_frame_leaves_before_the_wait_begins(self):
        """The daemon latches the permanent fatal and alerts on it. Delaying
        the frame by the length of the backoff would mean a deployment learns
        its WhatsApp is down an hour after it went down."""
        body = _js_method("onConnection")

        assert (body.index("reason: FATAL_LOGGED_OUT")
                < body.index("scheduleLogoutExit("))

    def test_the_open_transition_clears_the_run(self):
        """Beside `startFailures = 0`, which is the same rule for the
        in-process counter."""
        body = _js_method("onConnection")
        branch = body[body.index("if (connection === 'open')"):]

        assert "clearLogoutState();" in branch[:branch.index("return;")]

    def test_the_wait_is_derived_from_what_could_be_established(self):
        """The call-site half of ISSUE-501, and the mutation that otherwise
        passes this whole class: `logoutExitDelayMs(run.count)` is still a
        perfectly good expression that compiles, runs, and returns 500 for
        ever on a deployment that cannot record its run. Everything else here
        exercises `logoutWaitMs` in isolation and would stay green."""
        body = _js_method("onConnection")

        assert "const delay = logoutWaitMs(run);" in body
        assert "logoutExitDelayMs(run.count)" not in body

    def test_the_reported_marker_is_the_one_record_logout_returned(self):
        """The sibling of the pin above, and the mutation it exists for is a
        one-word one: `run.unknown` is a real key on the state object — it is
        what `readLogoutState` sets — so reading it here compiles, runs, and
        silently reports the wrong half of the union. The unreadable-file shape
        then still reports (both halves are true there) while the read-only
        directory, where the read is an ordinary `ENOENT` and only the write
        failed, reports nothing at all: `doctor` calls that deployment healthy
        for as long as it lasts. Measured — swapping the word leaves every
        other test in this file green."""
        body = _js_method("onConnection")

        assert "this.runUnrecorded = run.unrecorded === true;" in body

    def test_the_unrecorded_run_is_reported_before_the_wait(self):
        """It has to reach the daemon while the daemon can still be told. The
        frame goes out before `scheduleLogoutExit`, which on this path does not
        return for up to an hour."""
        body = _js_method("onConnection")

        assert (body.index("run_unrecorded: true")
                < body.index("scheduleLogoutExit("))

    def test_the_first_fatal_still_leaves_before_any_filesystem_work(self):
        """Why the marker rides a *second* frame rather than the first. The
        first one's position is load-bearing: `recordLogout` reads and writes a
        file, which on a hung mount blocks indefinitely, and the daemon must
        not learn its WhatsApp is down only once that returns."""
        body = _js_method("onConnection")
        branch = body[body.index("if (loggedOut) {"):]

        assert branch.index("reason: FATAL_LOGGED_OUT") < branch.index(
            "recordLogout("
        )

    def test_the_re_announced_verdict_carries_the_marker(self):
        """The daemon's latch is in memory, so a scheduler that restarted
        during the wait re-learns the logout from `announceReady` — and has to
        re-learn this with it, or `doctor` reports a deployment retrying every
        thirty seconds as one backing off correctly."""
        body = _js_method("announceReady")

        assert "run_unrecorded: this.runUnrecorded" in body

    def test_the_branch_waits_for_the_delay_it_computed(self):
        """The one thing a substring pin still has to say, and it is the
        mutation that otherwise passes the whole of this class: passing
        `run.count` where `delay` belongs makes the wait 1 to 6 milliseconds,
        the deadline already past at the first tick, and the backoff off
        entirely — while every assertion above stays green, because each one
        exercises `logoutExitDelayMs` in isolation and nothing else looks at
        what reaches the wait."""
        body = _js_method("onConnection")

        assert "scheduleLogoutExit(delay, () => process.exit(1));" in body

    # --- the wait loop, executed -------------------------------------------

    def _wait_outcome(self, session_dir, delay_ms, poll_ms, change_after_ms=None):
        """Run the real wait loop and report when it decided to exit.

        A top-level function taking its own exit and interval is what makes
        this possible: as a `Session` method it was unreachable, since
        `Session` is not exported, and the loop is the one piece of this work
        whose failure modes — an inverted comparison, a deadline computed
        wrongly, a tick that never reschedules — are invisible to a substring
        pin.
        """
        creds = session_dir / "creds.json"
        creds.write_text('{"me": 1}')
        change = (
            "setTimeout(() => require('fs').writeFileSync("
            f"{json.dumps(str(creds))}, '{{\"me\": 2, \"paired\": \"again\"}}'), "
            f"{change_after_ms});"
            if change_after_ms is not None else ""
        )
        outcome = self._run(
            f"const m = require({json.dumps(str(PROGRAM))});"
            "const started = Date.now();"
            "const say = (v) => {process.stdout.write(JSON.stringify(v));"
            "process.exit(0);};"
            f"{change}"
            # The give-up timer is what separates "waited out the deadline"
            # from "never rescheduled and is still sitting there".
            f"setTimeout(() => say(null), {delay_ms + 3000});"
            f"m.scheduleLogoutExit({delay_ms}, "
            "() => say(Date.now() - started), "
            f"{poll_ms});",
            session_dir,
            timeout=60,
        )
        return outcome

    def test_a_stable_credential_waits_out_the_whole_delay(self, tmp_path):
        """The control for the two below. Without it, a loop that exited at
        its first tick would satisfy every early-exit assertion in this file
        while having no backoff in it at all."""
        elapsed = self._wait_outcome(tmp_path, delay_ms=1200, poll_ms=50)

        assert elapsed is not None, "the wait never ended"
        assert elapsed >= 1200, elapsed

    def test_a_credential_replaced_mid_wait_ends_it_early(self, tmp_path):
        """The issue's first property, driven rather than asserted. Nothing in
        the re-pair flow restarts the systemd unit, so without this a session
        re-paired two minutes into an hour-long wait sits out the other
        fifty-eight."""
        elapsed = self._wait_outcome(
            tmp_path, delay_ms=30_000, poll_ms=50, change_after_ms=200,
        )

        assert elapsed is not None, "the wait never ended"
        assert elapsed < 5_000, elapsed

    def test_a_write_landing_before_the_first_poll_does_not_end_the_wait(
        self, tmp_path
    ):
        """The regression control for why the baseline is taken at the first
        poll rather than at schedule time.

        `saveCreds` is an async write, so one started by the login that has
        just failed can land after `scheduleLogoutExit` is called. With the
        baseline taken up front, that write reads as a re-pair and ends the
        wait at the first poll — on every rung, every cycle, capping the
        effective interval at the supervisor's own while `logout-backoff.json`
        keeps climbing and looks like a working backoff. Exactly the "success
        indistinguishable from a no-op" shape `.claude/rules/testbed.md`
        catalogues.

        Seeding the baseline at schedule time instead turns this red and
        leaves the two tests above green.
        """
        elapsed = self._wait_outcome(
            tmp_path, delay_ms=1200, poll_ms=400, change_after_ms=30,
        )

        assert elapsed is not None, "the wait never ended"
        assert elapsed >= 1200, elapsed

    # --- the link through the wait -----------------------------------------

    def test_the_daemon_link_reconnects_through_the_wait(self):
        """`stopping` alone would stop it: the flag is set before the wait and
        is also what a deliberate shutdown sets. With the wait now up to an
        hour, a scheduler restart landing inside one would otherwise leave a
        sidecar that neither reconnects nor exits."""
        source = PROGRAM.read_text()

        assert "if (session.stopping && !session.holdsVerdict()) return;" in source
        assert (
            "return this.loggedOut || this.credentialUnreadable || "
            "replacedLevel(this.replaced) > 0;"
        ) in source

    def test_the_verdict_is_re_announced_on_a_reconnected_link(self):
        """The daemon's permanent-fatal latch is in memory and only this frame
        sets it, so a scheduler that restarted during the wait has none —
        `doctor` and the admin alert would say "no sidecar connected" rather
        than "logged out, re-pair" for the rest of the rung."""
        body = _js_method("announceReady")

        assert "if (this.loggedOut)" in body
        assert body.index("FATAL_LOGGED_OUT") < body.index("MSG_READY")

    def test_a_second_logged_out_close_does_not_advance_the_ladder(self):
        """`if (this.stopping) return;` sits below this branch, and `mine()`
        still passes for the socket that just closed, so a repeated close
        carrying the same status re-enters. Harmless while the branch was one
        `setTimeout`; a rung per duplicate event now that it writes a
        persisted count."""
        body = _js_method("onConnection")
        branch = body[body.index("if (loggedOut) {"):]

        assert branch.index("if (this.loggedOut) return;") < branch.index(
            "recordLogout("
        )

    def test_the_dead_socket_is_dropped_before_the_wait(self):
        """`send`'s `connected()` guard answers a send with a definite
        `not_connected`; with the socket left in place, a send during the wait
        reaches `sendMessage` on a dead socket and settles the ledger
        `unknown`. It is also what makes `mine()` false, which is what stops a
        late `creds.update` moving the credential the wait fingerprints."""
        body = _js_method("onConnection")
        branch = body[body.index("if (loggedOut) {"):]

        assert branch.index("this.sock = null;") < branch.index(
            "scheduleLogoutExit("
        )

    def test_the_credential_writer_is_bound_to_the_live_socket(self):
        """Its three siblings are guarded and it was not. After a logout the
        socket is nulled, so this guard is what keeps a late save from moving
        `creds.json` under a wait that watches it."""
        body = _js_body("async open_()")

        assert "sock.ev.on('creds.update', () => {" in body
        assert "if (mine()) {\n        saveCreds()" in body


class TestTheSidecarCreatesPrivateFiles:
    """The session directory holds a full-account WhatsApp credential, and
    the program is the only place all three of its launch shapes pass through.

    The daemon's own spawn passes `umask=0o077`, which covers exactly one of
    them. On Ansible the sidecar is a systemd unit, whose default `UMask` is
    0022; on compose it is a service of its own, and a compose service cannot
    express a umask at all. So on both deployment shapes every key file
    Baileys wrote after pairing landed 0644, and `harden_session_files` — which
    runs once, when the bridge starts — could narrow what was there and not
    what a live session writes next.

    **Executed, not asserted against the source**, and it is one of the few
    things here that can be: `applyPrivateUmask` touches nothing Baileys owns,
    so `require('./index.js')` reaches it with no `node_modules` in the tree.
    A source assertion would say the call is written and not that a file
    created after it is private, which is the property.
    """

    @staticmethod
    def _file_mode_after(prelude: str, tmp_path) -> int:
        """Create a file in a child node process and report its mode.

        `prelude` runs first. The child is started under a deliberately wide
        umask, so a mode of 0600 can only have come from the program.
        """
        node = shutil.which("node")
        if node is None:
            pytest.skip("node is not installed")
        target = tmp_path / "creds.json"
        script = (
            "process.umask(0o022);"
            f"const m = require({json.dumps(str(PROGRAM))});"
            f"{prelude}"
            f"require('fs').writeFileSync({json.dumps(str(target))}, 'x');"
        )
        result = subprocess.run(
            [node, "-e", script], capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return target.stat().st_mode & 0o777

    def test_a_file_written_after_it_is_private(self, tmp_path):
        assert self._file_mode_after("m.applyPrivateUmask();", tmp_path) == 0o600

    def test_the_control_says_the_wide_mode_is_reachable(self, tmp_path):
        """Without the call the same write lands 0644, which is what the two
        external shapes were doing. A test asserting a mode has to be shown
        able to see the other one, or it is asserting the ambient umask."""
        assert self._file_mode_after("", tmp_path) == 0o644

    def test_the_entry_point_applies_it_before_anything_can_write(self):
        """Exporting it is what makes the test above possible; calling it is
        what makes it true of the deployment. `main` is the first thing in the
        program that can create a file, so the call is its first statement —
        ahead of the exit-2 arm, which has no log destination to write to and
        no reason to be the one branch outside the invariant."""
        lines = _js_function("main").splitlines()[1:]
        statements = [
            line.strip() for line in lines
            if line.strip() and not line.strip().startswith(("//", "*", "/*"))
        ]

        assert statements[0] == "applyPrivateUmask();"


class TestTheCredentialWritesAreAtomic:
    """A stop mid-write must not empty the paired credential (ISSUE-554).

    Baileys' `useMultiFileAuthState` writes `creds.json` with `writeFile` in
    place, which truncates and then writes, and the sidecar rewrites it on
    every connection open. A process stopped between the two left a 0-byte
    file, which Baileys then read as no credential at all: the session was
    gone, and nothing said so. The sidecar now carries its own auth state
    (`useAtomicAuthState`) whose every write goes to a private temp file,
    is fsynced, and is renamed over the target, and which keeps the last good
    `creds.json` as `creds.json.bak` to start from when the main file is
    unreadable.

    Executed through `node` with a stand-in for the three library helpers the
    auth state needs, so no `node_modules` is required.
    """

    _LIB = (
        "{initAuthCreds: () => ({registered: false, fresh: true}),"
        " BufferJSON: {replacer: (k, v) => v, reviver: (k, v) => v},"
        " proto: {Message: {AppStateSyncKeyData: {fromObject: (x) => x}}}}"
    )

    @staticmethod
    def _run(script: str) -> object:
        node = shutil.which("node")
        if node is None:
            pytest.skip("node is not installed")
        wrapped = (
            "process.umask(0o022);"
            f"const m = require({json.dumps(str(PROGRAM))});"
            "const fs = require('fs');"
            f"(async () => {{ {script} }})()"
            ".then((r) => process.stdout.write(JSON.stringify(r === undefined ? null : r)))"
            ".catch((e) => { process.stderr.write(String(e && e.stack)); process.exit(1); });"
        )
        result = subprocess.run(
            [node, "-e", wrapped], capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    # --- the write -------------------------------------------------------

    def test_an_interrupted_write_leaves_the_previous_contents(self, tmp_path):
        """The reported failure, reproduced: the writer dies after its temp
        file exists and before the rename. The target still reads as it did,
        and the temp file does not survive to be mistaken for anything."""
        target = tmp_path / "creds.json"
        target.write_text('{"registered": true}')

        outcome = self._run(
            "const real = fs.fsyncSync;"
            "fs.fsyncSync = () => { throw new Error('stopped mid-write'); };"
            "let threw = false;"
            f"try {{ m.writeFileAtomic({json.dumps(str(target))}, 'NEW'); }}"
            " catch (e) { threw = true; }"
            "fs.fsyncSync = real;"
            "return threw;"
        )

        assert outcome is True
        assert target.read_text() == '{"registered": true}'
        assert sorted(p.name for p in tmp_path.iterdir()) == ["creds.json"]

    def test_a_completed_write_replaces_the_file_at_0600(self, tmp_path):
        """The child runs under a 022 umask, so 0600 can only have come from
        the writer."""
        target = tmp_path / "creds.json"
        target.write_text("old")
        target.chmod(0o644)

        self._run(f"m.writeFileAtomic({json.dumps(str(target))}, 'new');")

        assert target.read_text() == "new"
        assert target.stat().st_mode & 0o777 == 0o600
        assert sorted(p.name for p in tmp_path.iterdir()) == ["creds.json"]

    def test_a_symlink_at_the_target_is_replaced_rather_than_followed(
        self, tmp_path
    ):
        outside = tmp_path / "outside"
        outside.write_text("untouched")
        session = tmp_path / "session"
        session.mkdir()
        (session / "creds.json").symlink_to(outside)

        self._run(
            f"m.writeFileAtomic({json.dumps(str(session / 'creds.json'))}, 'new');"
        )

        assert outside.read_text() == "untouched"
        assert not (session / "creds.json").is_symlink()
        assert (session / "creds.json").read_text() == "new"

    # --- the auth state --------------------------------------------------

    def _state(self, session: Path, then: str = "return {source: a.source, creds: a.state.creds};"):
        return self._run(
            f"const a = await m.useAtomicAuthState({json.dumps(str(session))}, {self._LIB});"
            + then
        )

    def test_saving_writes_the_credential_and_its_backup(self, tmp_path):
        out = self._state(
            tmp_path,
            "a.state.creds.registered = true; await a.saveCreds();"
            "return a.source;",
        )

        assert out == "fresh"
        assert json.loads((tmp_path / "creds.json").read_text())["registered"] is True
        assert (tmp_path / "creds.json.bak").read_text() == (
            tmp_path / "creds.json"
        ).read_text()
        for name in ("creds.json", "creds.json.bak"):
            assert (tmp_path / name).stat().st_mode & 0o777 == 0o600

    @pytest.mark.parametrize("damage", ["", "   \n", '{"registered": tr', "[]"])
    def test_an_unreadable_credential_starts_from_the_backup(
        self, tmp_path, damage
    ):
        (tmp_path / "creds.json").write_text(damage)
        (tmp_path / "creds.json.bak").write_text('{"registered": true, "me": "x"}')

        out = self._state(tmp_path)

        assert out == {"source": "backup", "creds": {"registered": True, "me": "x"}}
        # Restored on disk at once, so `session_is_registered` on the daemon's
        # side reads the same answer the sidecar is acting on.
        assert json.loads((tmp_path / "creds.json").read_text())["registered"] is True

    def test_an_unreadable_credential_with_no_backup_is_reported(
        self, tmp_path
    ):
        """Every deployment upgraded onto this has no backup yet, so this is
        the reported outage exactly. It must not read as a first pairing."""
        (tmp_path / "creds.json").write_text("")

        assert self._state(tmp_path)["source"] == "unreadable"
        assert (tmp_path / "creds.json").read_text() == ""

    def test_a_missing_credential_is_not_restored_from_the_backup(
        self, tmp_path
    ):
        """The writer never leaves `creds.json` missing, so a missing one
        beside a backup was removed on purpose."""
        (tmp_path / "creds.json.bak").write_text('{"registered": true}')

        assert self._state(tmp_path)["source"] == "fresh"
        assert not (tmp_path / "creds.json").exists()

    def test_it_refuses_to_run_without_the_library_helpers(self, tmp_path):
        """Without the replacer and reviver the Buffers in a credential are
        written in a form nothing revives; refusing is the safe direction."""
        assert self._run(
            f"try {{ await m.useAtomicAuthState({json.dumps(str(tmp_path))},"
            " {initAuthCreds: () => ({}), BufferJSON: {}, proto: null});"
            " return 'ran'; } catch (e) { return 'refused'; }"
        ) == "refused"

    def test_a_readable_credential_is_preferred_to_the_backup(self, tmp_path):
        (tmp_path / "creds.json").write_text('{"me": "main"}')
        (tmp_path / "creds.json.bak").write_text('{"me": "bak"}')

        assert self._state(tmp_path) == {"source": "main", "creds": {"me": "main"}}

    def test_no_credential_at_all_is_a_fresh_pairing(self, tmp_path):
        assert self._state(tmp_path) == {
            "source": "fresh", "creds": {"registered": False, "fresh": True},
        }

    def test_signal_keys_round_trip_through_the_atomic_writer(self, tmp_path):
        out = self._state(
            tmp_path,
            "await a.state.keys.set({'pre-key': {'1': {k: 1}, '2': {k: 2}},"
            " 'sender-key': {'g/a:b': {k: 3}}});"
            "await a.state.keys.set({'pre-key': {'2': null}});"
            "return await a.state.keys.get('pre-key', ['1', '2']);",
        )

        assert out == {"1": {"k": 1}, "2": None}
        # Baileys' own file-name rule, so an existing session directory reads
        # back under the new writer.
        assert (tmp_path / "sender-key-g__a-b.json").exists()
        assert (tmp_path / "pre-key-1.json").stat().st_mode & 0o777 == 0o600

    def test_message_secrets_are_not_written(self, tmp_path):
        """One file per message, for ever, for records nothing here reads. The
        other keys in the same call are still stored."""
        out = self._state(
            tmp_path,
            "await a.state.keys.set({'message-secret': {'m1': {secret: 's'}},"
            " 'pre-key': {'1': {k: 1}}});"
            "return await a.state.keys.get('message-secret', ['m1']);",
        )

        assert out == {"m1": None}
        assert [p.name for p in tmp_path.iterdir()] == ["pre-key-1.json"]

    def test_a_temp_file_left_by_a_killed_writer_is_swept_at_load(
        self, tmp_path
    ):
        prefix = self._run("return m.AUTH_TEMP_PREFIX;")
        stray = tmp_path / f"{prefix}creds.json.deadbeef"
        stray.write_text("half")

        self._state(tmp_path)

        assert not stray.exists()

    def test_the_session_opens_through_the_local_auth_state(self):
        """Pinned as the absence of the library's own writer as well as the
        presence of this one, since that is what it would silently revert
        to."""
        body = _js_body("async open_()")

        assert "useAtomicAuthState(SESSION_DIR, baileys)" in body
        assert "useMultiFileAuthState" not in body


class TestALostCredentialIsAFatalOfItsOwn:
    """An unreadable `creds.json` with no usable backup is a lost session, not
    a first pairing (ISSUE-552).

    The library reads an unparseable `creds.json` as no credential and starts
    a fresh, unregistered one, which offers a QR. On the reported outage that
    ran for fifteen hours: codes offered with no pairing window open, every
    close an ordinary 408, no `fatal`, so no latch, no alert and no doctor
    change. The sidecar now checks the stored credential before it opens
    anything and answers with a permanent `fatal` of its own, which reuses
    the unlinked-device path on the daemon's side.

    Driven through the whole program against a stand-in daemon socket that
    refuses a connection whose first line is not `hello`, as the bridge does.
    With no `node_modules` in the tree a program that reached `loadBaileys`
    would exit 3 and send no fatal, which is what the unfixed program does.
    """

    @staticmethod
    def _frames(tmp_path, creds: str | None, backup: str | None = None,
                listen_for: float = 3.0,
                linger_after_fatal: float | None = None,
                ) -> tuple[list[dict], int | None]:
        import socket

        node = shutil.which("node")
        if node is None:
            pytest.skip("node is not installed")
        # A short directory for the socket: AF_UNIX paths are capped near 104
        # bytes on macOS and pytest's tmp_path can exceed that.
        import tempfile
        sock_dir = Path(tempfile.mkdtemp(prefix="wa-"))
        sock_path = sock_dir / "s"
        # The daemon's move is done (ISSUE-1216), or the program refuses.
        (sock_dir / wa_state.MOVED_MARKER).write_text("")
        session = tmp_path / "session"
        session.mkdir()
        if creds is not None:
            (session / "creds.json").write_text(creds)
        if backup is not None:
            (session / "creds.json.bak").write_text(backup)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(sock_path))
        server.listen(1)
        server.settimeout(10)
        env = dict(os.environ)
        env["ISTOTA_BAILEYS_SOCKET"] = str(sock_path)
        env["ISTOTA_BAILEYS_SESSION_DIR"] = str(session)
        env["ISTOTA_BAILEYS_MEDIA_DIR"] = str(tmp_path / "media")
        proc = subprocess.Popen(
            [node, str(PROGRAM)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        frames: list[dict] = []
        try:
            conn, _ = server.accept()
            conn.settimeout(0.2)
            buffer = b""
            eof = False
            deadline = time.monotonic() + listen_for
            while time.monotonic() < deadline:
                try:
                    chunk = conn.recv(65536)
                except TimeoutError:
                    continue
                except socket.timeout:
                    continue
                if not chunk:
                    eof = True
                    break
                buffer += chunk
                if linger_after_fatal is not None and b'"fatal"' in buffer:
                    deadline = min(deadline, time.monotonic() + linger_after_fatal)
            frames = [json.loads(line) for line in buffer.splitlines() if line.strip()]
            # The bridge's `_negotiate` drops a connection whose first line is
            # not `hello`, so a frame sent ahead of it would never be read.
            assert not frames or frames[0]["type"] == "hello", frames
            conn.close()
            returncode = proc.poll()
            if returncode is None and eof:
                # The socket closes a moment before the exit status exists.
                with contextlib.suppress(subprocess.TimeoutExpired):
                    returncode = proc.wait(timeout=5)
        finally:
            proc.kill()
            proc.communicate(timeout=15)
            server.close()
            shutil.rmtree(sock_dir, ignore_errors=True)
        return frames, returncode

    @pytest.mark.parametrize("damage", ["", "{\"registered\": tr"])
    def test_an_unreadable_credential_is_a_permanent_fatal_and_never_a_qr(
        self, tmp_path, damage
    ):
        frames, returncode = self._frames(tmp_path, damage, linger_after_fatal=0.5)

        fatals = [f for f in frames if f["type"] == "fatal"]
        assert fatals and all(
            f["reason"] == _js_string_const("FATAL_CREDENTIAL_UNREADABLE")
            and f["permanent"] is True
            for f in fatals
        ), frames
        assert not [f for f in frames if f["type"] == "qr"]
        # Still up and holding the verdict, rather than exiting into a
        # supervisor's restart loop.
        assert returncode is None
        # The damaged file is evidence and is left as it was.
        assert (tmp_path / "session" / "creds.json").read_text() == damage

    def test_a_usable_backup_is_not_a_fatal(self, tmp_path):
        """The control. With a good backup the program goes on to open the
        library, and sends no fatal of this kind."""
        frames, _ = self._frames(
            tmp_path, "", backup='{"registered": true}', listen_for=2.0,
        )

        assert not [f for f in frames if f["type"] == "fatal"]

    def test_a_missing_dependency_tree_exits_rather_than_paging(self, tmp_path):
        """`loadBaileys` is a dynamic `import()`, which rejects with
        `ERR_MODULE_NOT_FOUND`. Matching only `require`'s `MODULE_NOT_FOUND`
        sent a missing tree down the retry path to a permanent `bad_session`,
        whose alert tells an operator to archive a credential that works."""
        if (SIDECAR_DIR / "node_modules").exists():
            pytest.skip("the dependency tree is installed here")
        # Generous: the read ends at the process's EOF, so only a loaded
        # machine waits it out, and 3s went red under a parallel run.
        frames, returncode = self._frames(tmp_path, None, listen_for=15.0)

        assert returncode == 3
        assert not [f for f in frames if f["type"] == "fatal"]

    def test_the_bridge_reads_it_as_permanent(self):
        from istota.transport.whatsapp.baileys_bridge import _PERMANENT_FATALS

        assert _js_string_const("FATAL_CREDENTIAL_UNREADABLE") in _PERMANENT_FATALS


class TestAReplacedConnectionIsBounded:
    """A second client on the same credential must not churn for hours
    (ISSUE-553).

    WhatsApp closes a connection with 440 (`connectionReplaced`) when another
    client logs in with the same credential. The sidecar read that as any
    transient close and reconnected three seconds later, so two clients
    knocked each other off every few seconds: 2,538 closes in five and a half
    hours on the reported outage, each reopen a credential save, with no
    alert. Now five in ten minutes latch the run, the sidecar yields, probes
    three times at 15 minutes, an hour and an hour, and then gives up for
    good. The run is on disk, so a restart neither resumes reconnecting nor
    earns a probe, and it ends on a stable open or on a credential change this
    process did not make.

    Driven through `Session` with a stand-in daemon link, a captured
    `setTimeout`, and the hold's credential watch replaced by a recorder, so a
    whole run executes in milliseconds with no `node_modules`.
    """

    _PRELUDE = (
        "const m = require({program});"
        "const fs = require('fs');"
        "const sent = [];"
        "const link = {{greeted: true, send: (t, f) => {{"
        " sent.push(Object.assign({{type: t}}, f)); return true; }}}};"
        "const timers = [];"
        "global.setTimeout = (fn, ms) => {{ timers.push({{fn, ms}}); return timers.length; }};"
        "global.clearTimeout = () => {{}};"
        "const baileys = {{DisconnectReason: {{loggedOut: 401, connectionReplaced: 440}}}};"
        "const make = () => {{"
        "  const s = new m.Session(link);"
        "  s.waits = []; s.exits = []; s.starts = 0;"
        "  s.watch = (delay, onDeadline, onChange, poll, baseline) => {{"
        "    s.waits.push({{delay, onDeadline, onChange, baseline}}); return () => {{}}; }};"
        "  s.exit = (c) => s.exits.push(c);"
        "  s.start = async () => {{ s.starts += 1; }};"
        "  return s;"
        "}};"
        "const close = (s, code) => {{ s.sock = {{}};"
        "  s.onConnection({{connection: 'close',"
        "  lastDisconnect: {{error: {{output: {{statusCode: code}}}}}}}}, baileys); }};"
        "const open = (s) => {{ s.sock = {{}}; s.onConnection({{connection: 'open'}}, baileys); }};"
        "const fatals = () => sent.filter((f) => f.type === 'fatal');"
        "const waitsOf = (s) => s.waits.map((w) => w.delay);"
    )

    def _go(self, tmp_path, body: str):
        session = tmp_path / "session"
        session.mkdir(exist_ok=True)
        script = (
            self._PRELUDE.format(program=json.dumps(str(PROGRAM)))
            + body
        )
        return TestTheLoggedOutBackoff._run(script, session_dir=session)

    @staticmethod
    def _out(expression: str) -> str:
        return f"process.stdout.write(JSON.stringify({expression}));"

    def test_one_replacement_is_reported_and_retried_later(self, tmp_path):
        out = self._go(tmp_path, (
            "const s = make(); close(s, 440);"
            + self._out(
                "{sent, delays: timers.map((t) => t.ms), stopping: s.stopping,"
                " sock: s.sock, state: m.readReplacedState(),"
                " wait: m.REPLACED_RECONNECT_MS}"
            )
        ))

        assert out["sent"] == [{
            "type": "fatal", "reason": "connection_replaced",
            "permanent": False, "replacements": 1, "latched": False,
            "announce": 0,
        }]
        assert out["delays"] == [out["wait"]]
        assert out["stopping"] is False
        # Dropped, so a send in the gap is answered `not_connected` definitely
        # rather than reaching a socket WhatsApp has closed.
        assert out["sock"] is None
        assert len(out["state"]["times"]) == 1
        assert out["state"]["latched_at"] is None

    def test_five_latch_and_the_alert_is_asked_for_once(self, tmp_path):
        out = self._go(tmp_path, (
            "const s = make();"
            "for (let i = 0; i < m.REPLACED_LATCH_COUNT; i++) close(s, 440);"
            "const latchedFrames = fatals().length;"
            "s.announceReady();"
            + self._out(
                "{fatals: fatals(), latchedFrames, waits: waitsOf(s),"
                " stopping: s.stopping, starts: s.starts,"
                " reconnects: timers.length, state: m.readReplacedState(),"
                " probe: m.REPLACED_PROBE_DELAYS_MS[0]}"
            )
        ))

        fatals = out["fatals"]
        latch = out["latchedFrames"]
        assert [f["latched"] for f in fatals[:latch]] == [False] * (latch - 1) + [True]
        assert fatals[latch - 1]["replacements"] == latch
        assert fatals[latch - 1]["announce"] == 1
        # Re-announced on a reconnected link, without asking for the alert again.
        assert fatals[-1]["latched"] is True and fatals[-1]["announce"] == 0
        assert out["stopping"] is True
        assert out["reconnects"] == latch - 1
        assert out["waits"] == [out["probe"]]
        assert out["state"]["announced"] == 1

    def test_the_probes_run_on_their_schedule_and_then_it_gives_up(self, tmp_path):
        out = self._go(tmp_path, (
            "const s = make();"
            "for (let i = 0; i < m.REPLACED_LATCH_COUNT; i++) close(s, 440);"
            "const probes = [];"
            "for (let i = 0; i < 3; i++) {"
            "  s.waits[s.waits.length - 1].onDeadline();"
            "  probes.push({starts: s.starts, stopping: s.stopping,"
            "    probes: m.readReplacedState().probes});"
            "  open(s); close(s, 440);"
            "}"
            + self._out(
                "{probes, waits: waitsOf(s), fatals: fatals(),"
                " state: m.readReplacedState(), stopping: s.stopping,"
                " delays: m.REPLACED_PROBE_DELAYS_MS}"
            )
        ))

        assert [p["starts"] for p in out["probes"]] == [1, 2, 3]
        assert [p["probes"] for p in out["probes"]] == [1, 2, 3]
        assert all(p["stopping"] is False for p in out["probes"])
        # 15 minutes, then an hour, then an hour, then no deadline at all.
        assert out["waits"][:3] == out["delays"]
        assert out["waits"][3] is None  # Infinity serializes as null
        last = out["fatals"][-1]
        assert last["permanent"] is True and last["announce"] == 2
        announces = [f["announce"] for f in out["fatals"] if f["announce"]]
        assert announces == [1, 2]
        assert out["state"]["given_up"] is True
        assert out["stopping"] is True

    def test_a_stable_open_ends_the_run(self, tmp_path):
        out = self._go(tmp_path, (
            "const s = make();"
            "for (let i = 0; i < m.REPLACED_LATCH_COUNT; i++) close(s, 440);"
            "s.waits[0].onDeadline(); open(s);"
            "const stable = timers.filter((t) => t.ms === m.REPLACED_STABLE_MS);"
            "const before = m.readReplacedState() !== null;"
            "stable[0].fn();"
            + self._out(
                "{stable: stable.length, before, after: m.readReplacedState(),"
                " ready: sent.filter((f) => f.type === 'ready').length,"
                " memory: s.replaced}"
            )
        ))

        assert out["stable"] == 1
        assert out["ready"] == 1
        assert out["before"] is True
        assert out["after"] is None and out["memory"] is None

    def test_an_open_that_closes_before_it_is_stable_does_not_end_it(self, tmp_path):
        out = self._go(tmp_path, (
            "const s = make();"
            "for (let i = 0; i < m.REPLACED_LATCH_COUNT; i++) close(s, 440);"
            "s.waits[0].onDeadline(); open(s);"
            "const stable = timers.filter((t) => t.ms === m.REPLACED_STABLE_MS)[0];"
            "close(s, 440); stable.fn();"
            + self._out("{state: m.readReplacedState(), stopping: s.stopping}")
        ))

        assert out["state"]["latched_at"] is not None
        assert out["stopping"] is True

    def test_a_restart_holds_rather_than_reconnecting(self, tmp_path):
        out = self._go(tmp_path, (
            "const a = make();"
            "for (let i = 0; i < m.REPLACED_LATCH_COUNT; i++) close(a, 440);"
            "sent.length = 0;"
            "const b = make();"
            "const holding = b.restoreReplacedRun();"
            "b.announceReady();"
            + self._out(
                "{holding, starts: b.starts, waits: waitsOf(b), sent,"
                " probe: m.REPLACED_PROBE_DELAYS_MS[0]}"
            )
        ))

        assert out["holding"] is True
        assert out["starts"] == 0
        assert 0 < out["waits"][0] <= out["probe"]
        # Told again, and not paged again.
        assert out["sent"][-1]["latched"] is True
        assert out["sent"][-1]["announce"] == 0

    def test_a_restart_mid_way_through_the_last_probe_gives_up(self, tmp_path):
        """The probe is counted before anything opens, so a restart does not
        buy a fourth."""
        out = self._go(tmp_path, (
            "const a = make();"
            "for (let i = 0; i < m.REPLACED_LATCH_COUNT; i++) close(a, 440);"
            "for (let i = 0; i < 2; i++) { a.waits[a.waits.length - 1].onDeadline(); close(a, 440); }"
            "a.waits[a.waits.length - 1].onDeadline();"
            "const b = make();"
            "const holding = b.restoreReplacedRun();"
            + self._out("{holding, starts: b.starts, state: m.readReplacedState()}")
        ))

        assert out["holding"] is True
        assert out["starts"] == 0
        assert out["state"]["given_up"] is True

    def test_a_credential_this_process_did_not_write_ends_the_run(self, tmp_path):
        out = self._go(tmp_path, (
            "const a = make();"
            "for (let i = 0; i < m.REPLACED_LATCH_COUNT; i++) close(a, 440);"
            "fs.writeFileSync(process.env.ISTOTA_BAILEYS_SESSION_DIR + '/creds.json', '{}');"
            "const b = make();"
            "const holding = b.restoreReplacedRun();"
            + self._out("{holding, state: m.readReplacedState()}")
        ))

        assert out["holding"] is False
        assert out["state"] is None

    def test_a_credential_this_process_saved_does_not(self, tmp_path):
        """Every open saves the credential, a probe's included. Refreshing the
        recorded stamp after our own save is what keeps that from reading as
        a re-pair."""
        out = self._go(tmp_path, (
            "const a = make();"
            "for (let i = 0; i < m.REPLACED_LATCH_COUNT; i++) close(a, 440);"
            "fs.writeFileSync(process.env.ISTOTA_BAILEYS_SESSION_DIR + '/creds.json', '{}');"
            "a.refreshReplacedStamp();"
            "const b = make();"
            "const holding = b.restoreReplacedRun();"
            + self._out("{holding}")
        ))

        assert out["holding"] is True

    def test_the_hold_watches_from_the_recorded_stamp_and_exits_on_a_change(
        self, tmp_path,
    ):
        out = self._go(tmp_path, (
            "const s = make();"
            "for (let i = 0; i < m.REPLACED_LATCH_COUNT; i++) close(s, 440);"
            "s.waits[0].onChange();"
            + self._out(
                "{baseline: s.waits[0].baseline, stamp: m.credentialStamp(),"
                " exits: s.exits}"
            )
        ))

        assert out["baseline"] == out["stamp"]
        assert out["exits"] == [1]

    def test_recent_closes_survive_a_restart(self, tmp_path):
        out = self._go(tmp_path, (
            "const a = make();"
            "for (let i = 0; i < m.REPLACED_LATCH_COUNT - 1; i++) close(a, 440);"
            "const b = make();"
            "const holding = b.restoreReplacedRun();"
            "close(b, 440);"
            + self._out("{holding, last: fatals()[fatals().length - 1]}")
        ))

        assert out["holding"] is False
        assert out["last"]["latched"] is True

    def test_a_logout_during_a_probe_ends_the_run(self, tmp_path):
        """The unlink's backoff and alert take over; the run would otherwise
        resume on restart and end in a give-up naming the wrong cause."""
        out = self._go(tmp_path, (
            "const s = make();"
            "for (let i = 0; i < m.REPLACED_LATCH_COUNT; i++) close(s, 440);"
            "s.waits[0].onDeadline(); close(s, 401);"
            + self._out("{state: m.readReplacedState(), memory: s.replaced}")
        ))

        assert out["state"] is None and out["memory"] is None

    def test_an_unlatched_run_ends_once_its_closes_age_out(self, tmp_path):
        out = self._go(tmp_path, (
            "const s = make(); close(s, 440);"
            "const kept = m.readReplacedState() !== null;"
            "s.replaced.times = [Date.now() - m.REPLACED_WINDOW_MS - 1];"
            "s.refreshReplacedStamp();"
            + self._out("{kept, state: m.readReplacedState()}")
        ))

        assert out["kept"] is True
        assert out["state"] is None

    @pytest.mark.requires_dac
    def test_an_unreadable_credential_at_a_probe_ends_the_run(self, tmp_path):
        """Branch review: a mode change moves no `mtime:size` stamp, so the run
        survived, each refused probe counted as spent, and it reached a
        give-up for the wrong cause while the real verdict was never sent."""
        session = tmp_path / "session"
        session.mkdir()
        (session / "creds.json").write_text('{"registered": true}')
        out = self._go(tmp_path, (
            "const s = make(); s.start = m.Session.prototype.start;"
            "for (let i = 0; i < m.REPLACED_LATCH_COUNT; i++) close(s, 440);"
            "fs.chmodSync(process.env.ISTOTA_BAILEYS_SESSION_DIR + '/creds.json', 0);"
            "s.waits.at(-1).onDeadline();"
            + self._out("{run: m.readReplacedState(), last: fatals().at(-1)}")
        ))

        assert out["last"]["reason"] == "credential_unreadable"
        assert out["run"] is None

    @pytest.mark.requires_dac
    def test_a_restart_with_an_unreadable_credential_does_not_resume_the_hold(
        self, tmp_path,
    ):
        session = tmp_path / "session"
        session.mkdir()
        (session / "creds.json").write_text('{"registered": true}')
        out = self._go(tmp_path, (
            "const a = make();"
            "for (let i = 0; i < m.REPLACED_LATCH_COUNT; i++) close(a, 440);"
            "fs.chmodSync(process.env.ISTOTA_BAILEYS_SESSION_DIR + '/creds.json', 0);"
            "const b = make();"
            "const holding = b.restoreReplacedRun();"
            + self._out("{holding, run: m.readReplacedState()}")
        ))

        assert out["holding"] is False
        assert out["run"] is None

    def test_a_probe_that_cannot_start_holds_again(self, tmp_path):
        """Branch review: `bad_session` reached from inside a probe left no hold
        and no timer, so the sidecar re-announced a transient latch for ever
        while doctor said it would retry on its own."""
        out = self._go(tmp_path, (
            "(async () => {"
            "const flush = () => new Promise((r) => setImmediate(r));"
            "const s = make(); s.start = m.Session.prototype.start;"
            "s.open_ = async () => { throw new Error('x'); };"
            "for (let i = 0; i < m.REPLACED_LATCH_COUNT; i++) close(s, 440);"
            "const before = s.waits.length;"
            "s.waits.at(-1).onDeadline(); await flush();"
            "for (let i = 0; i < 4; i++) { timers.at(-1).fn(); await flush(); }"
            + self._out(
                "{before, waits: waitsOf(s), stopping: s.stopping,"
                " bad: fatals().filter((f) => f.reason === 'bad_session').length,"
                " run: m.readReplacedState(), hour: m.REPLACED_PROBE_DELAYS_MS[1]}"
            )
            + "})();"
        ))

        assert len(out["waits"]) == out["before"] + 1
        assert out["waits"][-1] == out["hour"]
        assert out["stopping"] is True
        assert out["bad"] == 0
        assert out["run"]["probes"] == 1

    def test_a_restart_just_after_a_probe_opens_does_not_spend_it(self, tmp_path):
        """Branch review: the probe was counted before it opened and nothing
        was saved at the open, so a restart read an open probe as a failed one.
        After the third that gave up a working session."""
        out = self._go(tmp_path, (
            "const s = make();"
            "for (let i = 0; i < m.REPLACED_LATCH_COUNT; i++) close(s, 440);"
            "for (let i = 0; i < 2; i++) { s.waits.at(-1).onDeadline(); open(s); close(s, 440); }"
            "s.waits.at(-1).onDeadline(); open(s);"
            "const s2 = make(); const holding = s2.restoreReplacedRun();"
            "const stable = timers.filter((t) => t.ms > 0 && t.ms <= m.REPLACED_STABLE_MS);"
            + self._out(
                "{holding, run: m.readReplacedState(), probing: s2.probing,"
                " remaining: s2.stableRemainingMs}"
            )
        ))

        assert out["holding"] is False
        assert out["run"]["given_up"] is False
        assert out["run"]["probes"] == 3
        assert out["probing"] is True
        assert 0 < out["remaining"] <= 300_000

    def test_closes_outside_the_window_do_not_latch(self):
        out = TestTheLoggedOutBackoff._run(
            f"const m = require({json.dumps(str(PROGRAM))});"
            "let times = []; let r;"
            "for (let i = 0; i < m.REPLACED_LATCH_COUNT; i++) {"
            "  r = m.recordReplacement(times, i * m.REPLACED_WINDOW_MS); times = r.times;"
            "}"
            "process.stdout.write(JSON.stringify(r));"
        )

        assert out["latched"] is False
        assert out["count"] == 1

    def test_an_unreadable_run_is_no_run(self):
        out = TestTheLoggedOutBackoff._call(
            "[m.parseReplacedState(''), m.parseReplacedState('[]'),"
            " m.parseReplacedState('{\"announced\": 9}').announced]"
        )

        assert out == [None, None, 2]

    def test_another_close_is_unchanged(self, tmp_path):
        """The control: an ordinary transient close still reconnects at once,
        and reports itself as `disconnected` rather than as a replacement
        (#1008)."""
        out = self._go(tmp_path, (
            "const s = make(); close(s, 428);"
            + self._out("{sent, delays: timers.map((t) => t.ms)}")
        ))

        assert [f["reason"] for f in out["sent"]] == ["disconnected"]
        assert out["delays"] == [3000]

    def test_an_explicit_baseline_sees_a_change_before_the_first_poll(
        self, tmp_path,
    ):
        """`watchCredential` with a baseline compares at the first tick,
        where the logout wait adopts whatever it finds there."""
        session = tmp_path / "session"
        session.mkdir()
        out = TestTheLoggedOutBackoff._run(
            f"const m = require({json.dumps(str(PROGRAM))});"
            "const seen = [];"
            "m.watchCredential(10000, () => seen.push('deadline'),"
            "  () => seen.push('change'), 20, 'not-the-stamp');"
            "m.watchCredential(60, () => seen.push('control-deadline'),"
            "  () => seen.push('control-change'), 20);"
            "setTimeout(() => process.stdout.write(JSON.stringify(seen)), 200);",
            session_dir=session,
        )

        assert out == ["change", "control-deadline"]

    def test_the_bridge_does_not_read_the_reason_as_permanent(self):
        from istota.transport.whatsapp.baileys_bridge import (
            _PERMANENT_FATALS, _SIDECAR_OWN_FILES, FATAL_CONNECTION_REPLACED,
        )

        assert _js_string_const("FATAL_CONNECTION_REPLACED") == FATAL_CONNECTION_REPLACED
        assert FATAL_CONNECTION_REPLACED not in _PERMANENT_FATALS
        # Or `dir_holds_a_session` reads the run file as a paired session.
        assert "connection-replaced.json" in _SIDECAR_OWN_FILES


class TestThePinnedLibrary:
    def test_baileys_is_pinned_to_an_exact_version(self):
        """A range is what makes a sidecar that worked yesterday stop today:
        Baileys tracks a protocol WhatsApp changes without notice, so which
        version is installed has to be a fact about the commit."""
        manifest = json.loads((SIDECAR_DIR / "package.json").read_text())
        version = manifest["dependencies"]["@whiskeysockets/baileys"]

        # A prerelease suffix is allowed because 7.x is where WhatsApp's LID
        # addressing is implemented and it has published nothing else; what
        # stays refused is a *range*, which is the thing that makes a sidecar
        # that worked yesterday stop today. npm's own tags make that concrete
        # here: `latest` is the 7.0.0 prerelease while `legacy` is 6.7.24, and
        # a stranded 6.17.16 published before 6.7.18 outranks every real 6.7.x
        # by semver — so `^6` resolves to a build from seventeen months
        # earlier. Only an exact string is safe in either line.
        assert re.fullmatch(r"\d+\.\d+\.\d+(-[0-9A-Za-z.]+)?", version), (
            f"baileys is pinned as {version!r}; an exact version is required"
        )

    def test_sharp_is_a_dependency_of_ours(self):
        """Baileys makes an image's thumbnail and reads its dimensions with
        `sharp`, an optional peer since 7.1.1. Without it the send still
        succeeds and the picture arrives with neither."""
        manifest = json.loads((SIDECAR_DIR / "package.json").read_text())

        assert re.fullmatch(r"\d+\.\d+\.\d+", manifest["dependencies"]["sharp"])

    def test_it_declares_the_node_floor_the_library_needs(self):
        """Baileys 7 refuses to install below Node 20 — its `preinstall`
        script exits 1 — so a manifest still claiming 18 promises an install
        that cannot happen."""
        manifest = json.loads((SIDECAR_DIR / "package.json").read_text())

        assert manifest["engines"]["node"].startswith(">=20")

    def test_the_library_is_loaded_by_dynamic_import(self):
        """Baileys 7 is ESM-only, so a CommonJS `require` of it throws
        `ERR_REQUIRE_ESM` at the first session open — a failure no test
        reaching for the program's exports would ever see, because they never
        call this.

        Both halves are pinned. The dynamic `import()` is what makes the
        library loadable at all; `module.exports` staying is what lets the
        default suite load the program with no `node_modules` present and run
        its pure functions, which converting this file to ESM would have
        cost.
        """
        source = PROGRAM.read_text()
        start = source.index("async function loadBaileys()")
        body = source[start:source.index("\n}\n", start)]

        assert "import('@whiskeysockets/baileys')" in body
        assert "require('@whiskeysockets/baileys')" not in PROGRAM.read_text()
        assert "module.exports" in PROGRAM.read_text()

    def test_the_import_stays_lazy(self):
        """The specifier is resolved when a session opens, not when the
        module loads — which is the whole reason the default suite can
        `require` this program in a tree with no dependencies installed."""
        source = PROGRAM.read_text()

        assert source.index("async open_()") > source.index("async function loadBaileys()")
        assert "await loadBaileys()" in _js_body("async open_()")

    def test_it_is_private_so_it_cannot_be_published(self):
        manifest = json.loads((SIDECAR_DIR / "package.json").read_text())

        assert manifest["private"] is True

    def test_the_entry_point_agrees_with_the_manifest(self):
        manifest = json.loads((SIDECAR_DIR / "package.json").read_text())
        from istota.transport.whatsapp.baileys_bridge import SIDECAR_ENTRY

        assert manifest["main"] == SIDECAR_ENTRY


class TestTheLockfileInstallsThePinnedLibrary:
    """`npm ci` is the install verb everywhere, and it reads only this file.

    The manifest's exact version above is a fact about the commit only if the
    tree actually installed from it: `npm ci` refuses to resolve anything and
    takes the lockfile verbatim, so a lockfile naming a different version is
    the pin silently not holding. It is also what makes the install
    reproducible — integrity hashes rather than whatever the registry
    serves today, for a program that holds a full WhatsApp account.
    """

    def _lock(self) -> dict:
        return json.loads((SIDECAR_DIR / "package-lock.json").read_text())

    def test_it_installs_the_version_the_manifest_pins(self):
        manifest = json.loads((SIDECAR_DIR / "package.json").read_text())
        entry = self._lock()["packages"]["node_modules/@whiskeysockets/baileys"]

        assert entry["version"] == manifest["dependencies"]["@whiskeysockets/baileys"]

    def test_every_package_is_pinned_by_a_hash_of_some_kind(self):
        """Integrity for a registry tarball, a commit sha for a git one.

        npm records no `integrity` for a git dependency. What pins one is the
        40-character commit its URL fragment names, a git object being
        addressed by its own content. An entry with neither is a download
        nothing verifies at all.
        """
        unpinned = sorted(
            name
            for name, entry in self._lock()["packages"].items()
            if entry.get("resolved")
            and not entry.get("integrity")
            and not re.search(r"#[0-9a-f]{40}$", entry["resolved"])
        )

        assert unpinned == []

    def test_no_dependency_comes_from_git(self):
        """The image ships no git, so a git dependency would be a new need.

        `libsignal`, Baileys' cryptography, was one until 7.3.0 and now comes
        from the registry with an integrity hash like everything else.
        """
        git_deps = sorted(
            name.removeprefix("node_modules/")
            for name, entry in self._lock()["packages"].items()
            if str(entry.get("resolved", "")).startswith("git+")
        )

        assert git_deps == []

    def test_it_is_a_lockfile_npm_ci_can_read(self):
        """`npm ci` needs v2 or later; v1 has no `packages` map at all."""
        lock = self._lock()

        assert lock["lockfileVersion"] >= 2
        assert lock["name"] == json.loads(
            (SIDECAR_DIR / "package.json").read_text()
        )["name"]


class TestTheImageCopiesWhatTheProgramNeeds:
    """The Dockerfile is the devbox guard's own lesson one directory over.

    A Dockerfile can COPY a manifest, a lockfile or a script out of here as
    readily as a module, so it is the file most likely to fall out of step
    with the directory: a leaf added and not copied is an image that builds
    and then fails at require time, and a copy of something no longer here is
    a build that fails outright.
    """

    def _dockerfile(self) -> str:
        return (SIDECAR_DIR / "Dockerfile").read_text()

    def _directives(self) -> str:
        """The file with its comments removed.

        The comments in there name `npm install` and `USER node` in order to
        say why neither is used, so a scan of the whole text answers the
        opposite of the question being asked.
        """
        return "\n".join(
            line for line in self._dockerfile().splitlines()
            if not line.lstrip().startswith("#")
        )

    def _copied(self) -> set[str]:
        names: set[str] = set()
        for line in self._dockerfile().splitlines():
            match = re.match(r"^COPY\s+(?!--from)(.+)$", line.strip())
            if match:
                # The last word is the destination.
                names.update(match.group(1).split()[:-1])
        return names

    def test_everything_it_copies_is_in_this_directory(self):
        for name in sorted(self._copied()):
            assert (SIDECAR_DIR / name).exists(), (
                f"the Dockerfile copies {name!r}, which is not in "
                "docker/whatsapp-baileys/ — the build fails outright"
            )

    def test_it_copies_the_program_and_both_manifest_files(self):
        """The runtime set, and it is not "every entry": README.md and the
        Dockerfile itself are deliberately not in the image."""
        assert self._copied() == {"index.js", "package.json", "package-lock.json"}

    def test_it_installs_from_the_lockfile(self):
        """`npm install` would resolve afresh and quietly install a version
        this repository never pinned."""
        assert re.search(r"\bnpm ci\b", self._directives())
        assert not re.search(r"\bnpm install\b", self._directives())

    def test_it_installs_nothing_beyond_the_node_base(self):
        """The install step is `npm ci` and nothing else.

        Recorded because this image carried an `apt-get install git` and a
        GitHub ssh-to-https rewrite for one commit, on the reading that its two
        git dependencies needed them. A build with neither, checked for
        `node_modules/libsignal`, says otherwise — npm fetches a hosted git
        dependency as a codeload tarball. Nothing here can measure that, so
        what this holds is the smaller claim: if either comes back, it comes
        back with a reason, rather than by habit.
        """
        assert not re.search(r"\bapt-get\b", self._directives())
        assert "GIT_CONFIG" not in self._directives()

    def test_it_runs_the_entry_point_the_bridge_names(self):
        from istota.transport.whatsapp.baileys_bridge import SIDECAR_ENTRY

        assert f'CMD ["node", "/app/{SIDECAR_ENTRY}"]' in self._dockerfile()

    def test_the_context_excludes_the_dependency_tree(self):
        """The role installs node_modules into this same directory.

        The compose build context *is* this directory, so on a host that has
        run the play — or on any checkout where somebody ran `npm ci` by hand
        — a build would transfer a few hundred megabytes the Dockerfile copies
        nothing out of. It installs from the lockfile instead.
        """
        ignored = {
            line.strip()
            for line in (SIDECAR_DIR / ".dockerignore").read_text().splitlines()
            if line.strip() and not line.startswith("#")
        }

        assert "node_modules" in ignored
        # Nothing the Dockerfile copies may be ignored, or the build fails on
        # a file the context no longer carries.
        assert not (ignored & self._copied())

    def test_it_declares_no_user(self):
        """`ensure_session_dir` refuses a session directory owned by another
        uid rather than adopting it, so the sidecar and the daemon have to run
        as the same user — and the istota image declares no USER either. A
        `USER node` here builds cleanly and then cannot read the credential
        the daemon paired."""
        assert not re.search(r"^USER\s", self._directives(), re.M)


class TestTheChatAddressUnderLid:
    """Which address an inbound message is attributed to.

    WhatsApp addresses an ordinary one-to-one chat by **LID** — a durable
    per-contact id in its own namespace, carrying no phone number — and puts
    the sender's phone-number JID on the message key as `senderPn`. The
    daemon's whole Baileys identity story is the phone JID: `normalize_jid`
    accepts `@s.whatsapp.net` alone, `jid_number` takes the E.164 out of it to
    compare against the operator's configured bootstrap number, and
    `address_for_binding` renders that same spelling back as a destination. A
    LID therefore resolves to nothing the daemon can act on.

    Observed on a live deployment: a paired session, a message delivered, and
    `remoteJid` ending `@lid` with `senderPn` populated — dropped by the
    sidecar's own forwardable-JID filter, silently, so neither side logged a
    thing.

    Driven through `node` rather than read off the source, because the
    substitution decides **which principal an inbound message acts as** and a
    source assertion about that is a second copy of the rule.
    """

    _call = staticmethod(TestTheSidecarsPureFunctions._call)

    @staticmethod
    def _key(**fields) -> str:
        return json.dumps(fields)

    def test_a_lid_chat_is_attributed_to_the_senders_phone_jid(self):
        """Baileys 7 spells it `remoteJidAlt` — the *other* namespace's address
        for the same correspondent, which in a LID-addressed chat is the phone
        JID."""
        key = self._key(
            remoteJid="100000000000042@lid",
            remoteJidAlt="13105551234@s.whatsapp.net",
        )
        assert self._call(f"m.chatAddress({key})") == "13105551234@s.whatsapp.net"

    def test_the_6_7_spelling_is_still_read(self):
        """`senderPn` was 6.7.x's name for it. Kept as a fallback so the
        function does not depend on which version is installed — a downgrade
        is then a version change rather than a silent return to the bug this
        was written for."""
        key = self._key(
            remoteJid="100000000000042@lid",
            senderPn="13105551234@s.whatsapp.net",
        )
        assert self._call(f"m.chatAddress({key})") == "13105551234@s.whatsapp.net"

    def test_the_v7_field_wins_when_both_are_present(self):
        key = self._key(
            remoteJid="100000000000042@lid",
            remoteJidAlt="13105551234@s.whatsapp.net",
            senderPn="19995550000@s.whatsapp.net",
        )
        assert self._call(f"m.chatAddress({key})") == "13105551234@s.whatsapp.net"

    def test_a_phone_addressed_chat_keeps_its_own_address(self):
        """The control. A chat WhatsApp still addresses by number must not
        start being attributed to a different field of the same key — the
        substitution is scoped to the namespace that needs it."""
        key = self._key(
            remoteJid="13105551234@s.whatsapp.net",
            remoteJidAlt="19995550000@lid",
        )
        assert self._call(f"m.chatAddress({key})") == "13105551234@s.whatsapp.net"

    def test_a_group_keeps_its_own_address(self):
        key = self._key(remoteJid="120363000000000000@g.us", senderPn=None)
        assert self._call(f"m.chatAddress({key})") == "120363000000000000@g.us"

    def test_a_lid_chat_with_no_phone_jid_yields_nothing(self):
        """The residual, held as a test so it stays a decision. A contact
        whose number WhatsApp withholds cannot enroll and cannot resolve on
        this adapter, and the honest answer is a named drop rather than
        forwarding a LID the daemon would refuse one layer later."""
        for pn in (None, "", "100000000000042@lid", "not-a-jid", 12345):
            key = self._key(
                remoteJid="100000000000042@lid", remoteJidAlt=pn, senderPn=pn,
            )
            assert self._call(f"m.chatAddress({key})") == "", pn

    def test_the_accounts_lid_is_read_from_either_side_of_the_key(self):
        """#1384: a LID-addressed chat carries it as the chat's own address, a
        phone-addressed one as the alternate."""
        for fields in (
            {"remoteJid": "100000000000042@lid",
             "remoteJidAlt": "13105551234@s.whatsapp.net"},
            {"remoteJid": "13105551234@s.whatsapp.net",
             "remoteJidAlt": "100000000000042@lid"},
        ):
            key = self._key(**fields)
            assert self._call(f"m.chatLid({key})") == "100000000000042@lid"
        for expression in (
            'm.chatLid({remoteJid: "13105551234@s.whatsapp.net"})',
            "m.chatLid(null)", "m.chatLid({remoteJid: 42, remoteJidAlt: 7})",
        ):
            assert self._call(expression) == "", expression
        phone_group = self._key(
            participant="13105551234@s.whatsapp.net",
            participantAlt="100000000000042@lid",
        )
        assert self._call(f"m.groupSender({phone_group}, new Map())") == {
            "jid": "13105551234@s.whatsapp.net", "lid": "100000000000042@lid",
        }
        assert "chatLid(message.key)" in _js_body("async handleMessages(event)")

    def test_a_missing_or_malformed_key_yields_nothing(self):
        for expression in ("m.chatAddress(null)", "m.chatAddress({})",
                           "m.chatAddress({remoteJid: 42})"):
            assert self._call(expression) == "", expression

    def test_the_phone_domain_it_produces_is_the_one_the_daemon_accepts(self):
        """Driven both ways: a spelling this side invents is a message the
        daemon refuses at `normalize_jid`, which is the silent drop one layer
        down from the one being fixed."""
        key = self._key(
            remoteJid="100000000000042@lid",
            remoteJidAlt="13105551234:7@s.whatsapp.net",
        )
        produced = self._call(f"m.chatAddress({key})")

        assert identity.normalize_jid(produced) == "13105551234@s.whatsapp.net"
        assert identity.jid_number(produced) == "+13105551234"


class TestAnUndecryptedMessageIsNotForwarded:
    """A message Baileys could not decrypt **yet**, and why forwarding one
    loses the message for good.

    A linked device that cannot decrypt a stanza gets a placeholder rather
    than nothing: Baileys emits it through `messages.upsert` with
    `messageStubType = CIPHERTEXT` and no `message` content at all, then sends
    WhatsApp a retry request, and WhatsApp re-sends **the same message id**
    re-encrypted. So the placeholder is a promise of a real delivery, not a
    message.

    Forwarding it was wrong twice over, and the second is the expensive half.
    The user is told "that WhatsApp message type is not supported yet" about
    an ordinary text message, which is false. And `_claim` writes the id into
    `processed_whatsapp` — so every retry that follows, carrying the decrypted
    text, is refused as a duplicate. Observed on a live deployment: one claim
    row at `unsupported_type` and three `whatsapp.inbound.duplicate` lines
    behind it, and the message never arrived.

    Dropping it is what lets the retry through, and it is the direction that
    fails safe: the worst case is silence on a message WhatsApp never managed
    to redeliver, against a guaranteed loss the other way.
    """

    _call = staticmethod(TestTheSidecarsPureFunctions._call)

    @staticmethod
    def _msg(content) -> str:
        return json.dumps({"message": content} if content is not None else {})

    @pytest.mark.parametrize("content", [None, {}])
    def test_a_message_with_no_content_is_not_a_message(self, content):
        assert self._call(f"m.hasReadableContent({self._msg(content)})") is False

    def test_metadata_alone_is_not_content(self):
        """`messageContextInfo` and a sender-key distribution ride *alongside*
        content. Arriving on their own they are the same placeholder in a
        different spelling, and reading them as a message reintroduces the
        claim this exists to withhold."""
        for content in ({"messageContextInfo": {}},
                        {"senderKeyDistributionMessage": {}},
                        {"messageContextInfo": {}, "senderKeyDistributionMessage": {}}):
            assert self._call(f"m.hasReadableContent({self._msg(content)})") is False, content

    def test_a_real_message_is_still_a_message(self):
        """The control, and it carries the case that must not regress: an
        `imageMessage` is genuinely an unsupported *type* and has to keep
        reaching the daemon, which answers for it and claims the id. Only a
        message that was never received is withheld."""
        for content in ({"conversation": "hi"},
                        {"extendedTextMessage": {"text": "hi"}},
                        {"messageContextInfo": {}, "conversation": "hi"},
                        {"imageMessage": {}},
                        {"audioMessage": {}},
                        {"ephemeralMessage": {"message": {"conversation": "hi"}}}):
            assert self._call(f"m.hasReadableContent({self._msg(content)})") is True, content

    def test_the_shape_of_an_undecrypted_message_is_reportable(self):
        """The drop has to say something, or this is the silent discard the
        LID break already was."""
        assert self._call("m.messageShape({})") == "none"


class TestTheSentMessageCacheServesARetry:
    """Answering the recipient's "I could not decrypt that" — and why not
    answering it leaves the message unreadable for good.

    Signal encryption is per device and per session, and the first message
    after a session goes stale routinely fails to decrypt on the far side.
    WhatsApp's own remedy is a **retry receipt**: the recipient asks for the
    message again, the sender re-encrypts against a fresh session and relays
    it. Baileys implements the receiving half and delegates the one thing only
    the caller has — the message body — to a `getMessage` hook, whose default
    is `async () => undefined` and whose source carries the matching TODO
    ("implement a cache to store the last 256 sent messages"). The sidecar
    passed no hook, so `sendMessagesAgain` logged "message not available" and
    relayed nothing.

    Observed on a live deployment across three sidecar restarts in ten
    minutes: the first two replies reached `read` on sessions fresh from
    pairing, and every reply after them stuck at `accepted` with the recipient
    showing "Waiting for this message. This may take a while." for ever. The
    self-heal WhatsApp designed for exactly that state was switched off.

    **In memory and nowhere else.** The value is a person's message body, and
    the session directory holds a full-account credential rather than a
    transcript — nothing in this program writes content to disk, and a
    resend cache is not the thing to start with. The cost is the residual in
    `whatsapp.md`: a retry arriving after a restart finds an empty cache.
    """

    _call = staticmethod(TestTheSidecarsPureFunctions._call)

    def test_a_sent_message_can_be_recalled_by_its_id(self):
        assert self._call(
            '(() => { m.rememberSent("A1", {conversation: "hi"});'
            ' return m.recallSent("A1"); })()'
        ) == {"conversation": "hi"}

    def test_an_unknown_id_recalls_nothing(self):
        """`undefined` rather than a stub: Baileys branches on falsy and
        relays nothing, which is the honest answer for a message this process
        never sent or no longer holds."""
        assert self._call('m.recallSent("nope") === undefined') is True

    @pytest.mark.parametrize("bad", ["null", '""', "42", "undefined"])
    def test_an_unusable_id_is_neither_stored_nor_recalled(self, bad):
        assert self._call(
            f'(() => {{ m.rememberSent({bad}, {{conversation: "hi"}});'
            f' return m.recallSent({bad}) === undefined; }})()'
        ) is True

    def test_a_send_with_no_content_is_not_cached(self):
        """A `sendMessage` result carrying no `message` is nothing to relay,
        and storing the absence would answer a retry with a falsy value the
        cache had to hold a slot for."""
        assert self._call(
            '(() => { m.rememberSent("A2", undefined);'
            ' return m.recallSent("A2") === undefined; })()'
        ) is True

    def test_the_cache_is_bounded_and_evicts_the_oldest(self):
        """Unbounded, this is a process that never restarts holding every
        message body it ever sent. 256 is Baileys' own number, from the TODO
        this implements."""
        limit = self._call("m.SENT_CACHE_LIMIT")
        assert limit == 256

        assert self._call(
            "(() => {"
            f" for (let i = 0; i < {limit} + 1; i++)"
            '  m.rememberSent("id" + i, {conversation: String(i)});'
            ' return {'
            '  first: m.recallSent("id0") === undefined,'
            f'  second: m.recallSent("id1") !== undefined,'
            f'  last: m.recallSent("id{limit}") !== undefined,'
            ' }; })()'
        ) == {"first": True, "second": True, "last": True}

    def test_re_sending_an_id_does_not_grow_the_cache(self):
        """A repeat of a known id refreshes rather than occupying a second
        slot, or a retry loop against one message evicts everything else."""
        assert self._call(
            '(() => { for (let i = 0; i < 400; i++)'
            '  m.rememberSent("same", {conversation: String(i)});'
            ' return m.recallSent("same"); })()'
        ) == {"conversation": "399"}


class TestTheReadmeSaysWhatIsNotCovered:
    """A coverage gap that is written down is a decision; one that is not is
    a reader assuming the tier covers something it cannot."""

    def test_it_names_the_manual_step(self):
        text = (SIDECAR_DIR / "README.md").read_text()

        assert "istota whatsapp pair" in text
        assert "real WhatsApp account" in text


class TestTheGroupFunctions:
    """Multiplayer D6, driven through `node`: who posted a group message,
    whether it mentions the bot, and what a roster carries.

    Each decides which principal a group turn acts as or whether the bot
    speaks, so they are executed rather than read off the source.
    """

    _call = staticmethod(TestTheSidecarsPureFunctions._call)

    def test_a_phone_addressed_sender_crosses_as_its_jid(self):
        key = json.dumps({"remoteJid": "120363000000000001@g.us",
                          "participant": "15551234567@s.whatsapp.net"})
        assert self._call(f"m.groupSender({key})") == {
            "jid": "15551234567@s.whatsapp.net", "lid": "",
        }

    def test_a_lid_sender_takes_its_number_from_the_key(self):
        key = json.dumps({"participant": "100000000000042@lid",
                          "participantAlt": "15551234567@s.whatsapp.net"})
        assert self._call(f"m.groupSender({key})") == {
            "jid": "15551234567@s.whatsapp.net", "lid": "100000000000042@lid",
        }

    def test_a_lid_sender_takes_its_number_from_the_roster(self):
        key = json.dumps({"participant": "100000000000042:3@lid"})
        roster = 'new Map([["100000000000042@lid", "15551234567@s.whatsapp.net"]])'
        assert self._call(f"m.groupSender({key}, {roster})") == {
            "jid": "15551234567@s.whatsapp.net", "lid": "100000000000042:3@lid",
        }

    def test_a_withheld_number_crosses_as_the_lid_alone(self):
        """D1: a guest. Never a guessed phone JID."""
        key = json.dumps({"participant": "100000000000042@lid"})
        assert self._call(f"m.groupSender({key}, new Map())") == {
            "jid": "", "lid": "100000000000042@lid",
        }

    def test_a_mention_of_the_paired_account_is_seen_through_its_device_suffix(self):
        message = json.dumps({"message": {"extendedTextMessage": {
            "text": "@bot hi",
            "contextInfo": {"mentionedJid": ["15550000000@s.whatsapp.net"]},
        }}})
        bot = '["15550000000:12@s.whatsapp.net", "99900000000:12@lid"]'
        assert self._call(f"m.mentionsBot({message}, {bot})") is True

    def test_a_mention_of_somebody_else_is_not_a_mention_of_the_bot(self):
        message = json.dumps({"message": {"extendedTextMessage": {
            "text": "@alice hi",
            "contextInfo": {"mentionedJid": ["15551234567@s.whatsapp.net"]},
        }}})
        bot = '["15550000000:12@s.whatsapp.net"]'
        assert self._call(f"m.mentionsBot({message}, {bot})") is False

    def test_the_mention_list_names_each_token_in_the_body(self):
        """ISSUE-601: a LID mention, a phone mention, the bot's own LID, and a
        mention whose token the body does not carry."""
        message = json.dumps({"message": {"extendedTextMessage": {
            "text": "@99900000000 hi @100000000000042 and @15557654321",
            "contextInfo": {"mentionedJid": [
                "99900000000@lid",
                "100000000000042@lid",
                "15557654321@s.whatsapp.net",
                "388000000000000@lid",
            ]},
        }}})
        bot = '["15550000000:12@s.whatsapp.net", "99900000000:12@lid"]'
        roster = 'new Map([["100000000000042@lid", "15551234567@s.whatsapp.net"]])'
        assert self._call(f"m.groupMentions({message}, {bot}, {roster})") == [
            {"token": "@99900000000", "jid": "", "lid": "", "bot": True},
            {"token": "@100000000000042", "jid": "15551234567@s.whatsapp.net",
             "lid": "100000000000042@lid", "bot": False},
            {"token": "@15557654321", "jid": "15557654321@s.whatsapp.net",
             "lid": "", "bot": False},
        ]

    def test_a_message_with_no_mentions_has_an_empty_list(self):
        message = json.dumps({"message": {"conversation": "@123 hi"}})
        assert self._call(f"m.groupMentions({message}, [], new Map())") == []

    def test_a_roster_leaves_the_bot_out_and_keeps_both_spellings(self):
        participants = json.dumps([
            {"id": "100000000000042@lid", "phoneNumber": "15551234567@s.whatsapp.net"},
            {"id": "15550000000@s.whatsapp.net"},
            {"id": "388000000000000@lid"},
            {"id": "not-a-jid"},
        ])
        bot = '["15550000000:12@s.whatsapp.net"]'
        assert self._call(f"m.rosterParticipants({participants}, {bot})") == [
            {"jid": "15551234567@s.whatsapp.net", "lid": "100000000000042@lid"},
            {"jid": "", "lid": "388000000000000@lid"},
        ]

    def test_a_roster_it_cannot_carry_whole_says_so(self):
        """An entry left out reads as somebody who left the group (#1367)."""
        user = "{id: '15551234567@s.whatsapp.net'}"
        lid = "{id: '100000000000042@lid'}"
        assert self._call(f"m.rosterIsComplete([{user}, {lid}])") is True
        assert self._call(f"m.rosterIsComplete([{user}, {{id: '1555@hosted'}}])") is False
        assert self._call(f"m.rosterIsComplete([{user}, null])") is False
        assert self._call(f"m.rosterIsComplete(Array(1025).fill({user}))") is False

    def test_the_session_listens_for_group_membership_and_can_leave(self):
        """Source assertions, which catch a deletion and not a subtle change:
        nothing in any tier reaches a real group."""
        source = PROGRAM.read_text()
        assert "sock.ev.on('group-participants.update'" in source
        assert "this.sock.groupLeave(jid)" in source
        assert "if (type === MSG_LEAVE_GROUP)" in source
        handler = source.split("if (type === MSG_FETCH_ROSTER)")[1].split("return;")[0]
        assert "session.sendGroupRoster(payload && payload.group_jid)" in handler


class TestTheSidecarsOutboundMedia:
    """The image half of a send (ISSUE-639), executed.

    The daemon names a staged file and the sidecar reads it; what is driven
    here is every check between the name on the wire and the bytes handed to
    Baileys, and `Session.send` against a recording socket, so the one-send
    shape (one `send_result` per request, the last id kept) is asserted on
    what the program does rather than what its source says.
    """

    _call = TestTheSidecarsInboundMedia._call
    _run = TestTheSidecarsInboundMedia._run

    def test_the_name_rule_is_the_daemons(self):
        source = PROGRAM.read_text()
        match = re.search(r"const STAGED_NAME_RE = /\^(.*)\$/;", source)
        assert match is not None
        assert match.group(1) == media.STAGED_NAME_RE.pattern

    def test_the_types_are_what_the_daemon_stages(self):
        assert sorted(self._call("[...m.OUTBOUND_MEDIA_TYPES]")) == [
            "image/jpeg", "image/png",
        ]

    @pytest.mark.parametrize(
        "part,ok",
        [
            ({"name": "out-0123abcd.png", "mimetype": "image/png", "kind": "image"}, True),
            ({"name": "../x.png", "mimetype": "image/png", "kind": "image"}, False),
            ({"name": "a/b.png", "mimetype": "image/png", "kind": "image"}, False),
            ({"name": ".hidden", "mimetype": "image/png", "kind": "image"}, False),
            ({"name": "out.svg", "mimetype": "image/svg+xml", "kind": "image"}, False),
            ({"name": "out.ogg", "mimetype": "audio/ogg", "kind": "audio"}, False),
            ("out.png", False),
        ],
    )
    def test_only_a_plain_staged_image_is_read(self, part, ok):
        assert (self._call(f"m.outboundMedia({json.dumps(part)})") is not None) is ok

    def test_a_link_and_an_oversized_file_are_not_read(self, tmp_path):
        (tmp_path / "out-a.png").write_bytes(b"PNG data")
        (tmp_path / "secret").write_bytes(b"secret")
        os.symlink(tmp_path / "secret", tmp_path / "out-link.png")
        with open(tmp_path / "out-big.png", "wb") as handle:
            handle.truncate(media.MAX_MEDIA_BYTES + 1)
        found = self._call(
            "['out-a.png', 'out-link.png', 'out-big.png', 'missing.png']"
            ".map((n) => { const b = m.readOutboundMedia("
            f"{json.dumps(str(tmp_path))}, n); return b ? b.toString() : null; }})",
        )

        assert found == ["PNG data", None, None, None]

    def test_a_short_reply_is_the_caption_and_a_long_one_follows(self):
        short, long_, alone = self._call(
            "[m.outboundContents('hi cat', {mimetype: 'image/png', caption: 'hi'},"
            "   Buffer.from('x')),"
            " m.outboundContents('alt', {mimetype: 'image/png',"
            "   caption: 'y'.repeat(m.CAPTION_LIMIT + 1)}, Buffer.from('x')),"
            " m.outboundContents('hi cat', {mimetype: 'image/png', caption: 'hi'}, null)]"
            ".map((list) => list.map((c) => [Object.keys(c).sort(),"
            "  (c.caption || c.text || '').length]))"
        )

        assert short == [[["caption", "image", "mimetype"], 2]]
        assert long_ == [[["image", "mimetype"], 0], [["text"], 1025]]
        # Unread: the alt-text rendering goes, not the bare caption.
        assert alone == [[["text"], 6]]

    def _send(self, tmp_path, payload):
        script = (
            f"const m = require({json.dumps(str(PROGRAM))});"
            "const answers = []; const contents = [];"
            "const link = {greeted: true, send: (t, f) => {"
            " answers.push(Object.assign({type: t}, f)); return true; }};"
            "const s = new m.Session(link);"
            "s.open = true;"
            "s.sock = {sendMessage: async (to, c) => {"
            " contents.push(Object.keys(c).sort());"
            " return {key: {id: 'id' + contents.length}, message: {}}; }};"
            f"s.send({json.dumps(payload)}).then(() =>"
            " process.stdout.write(JSON.stringify({answers, contents})));"
        )
        return self._run(script, media_dir=tmp_path)

    def test_a_send_with_its_image_is_one_answer(self, tmp_path):
        (tmp_path / "out-a.png").write_bytes(b"PNG data")

        out = self._send(tmp_path, {
            "request_id": "r1", "to": "1@s.whatsapp.net", "text": "x" * 1100 + " cat",
            "kind": "service",
            "media": {"name": "out-a.png", "mimetype": "image/png", "kind": "image",
                      "caption": "x" * 1100},
        })

        assert out["contents"] == [["image", "mimetype"], ["text"]]
        assert out["answers"] == [{
            "type": "send_result", "request_id": "r1", "ok": True,
            "message_id": "id2",
        }]

    def test_an_unreadable_image_sends_the_text_alone(self, tmp_path):
        out = self._send(tmp_path, {
            "request_id": "r1", "to": "1@s.whatsapp.net", "text": "hello",
            "kind": "service",
            "media": {"name": "out-gone.png", "mimetype": "image/png", "kind": "image"},
        })

        assert out["contents"] == [["text"]]
        assert out["answers"][0]["ok"] is True

    def test_nothing_to_send_is_refused_before_trying(self, tmp_path):
        out = self._send(tmp_path, {
            "request_id": "r1", "to": "1@s.whatsapp.net", "text": "",
            "kind": "service",
            "media": {"name": "out-gone.png", "mimetype": "image/png", "kind": "image"},
        })

        assert out["contents"] == []
        assert out["answers"] == [{
            "type": "send_result", "request_id": "r1", "ok": False,
            "reason": "rejected", "definite": True,
        }]


class TestTheSidecarFetchesAClaimedFile:
    """`Session.fetchMedia` (ISSUE-658), executed against a stand-in link and
    a stubbed download: only a message still in the inbound cache, in the
    chat named, with a file this surface fetches, is fetched."""

    _run = TestTheSidecarsInboundMedia._run

    GROUP = "120363000000000001@g.us"

    def _fetch(self, remembered, payload):
        script = (
            f"const m = require({json.dumps(str(PROGRAM))});"
            "const answers = []; const fetched = [];"
            "const link = {greeted: true, send: (t, f) => {"
            " answers.push(Object.assign({type: t}, f)); return true; }};"
            "const s = new m.Session(link); s.sock = {};"
            "s.downloadMedia = async (message) => { fetched.push(message.key.id);"
            " return {media_name: 'aa.jpg', media_mime: 'image/jpeg',"
            "  media_bytes: 3, media_error: null}; };"
            f"for (const [chat, message] of {json.dumps(remembered)})"
            " m.rememberInbound(chat, message);"
            f"s.fetchMedia({json.dumps(payload)}).then(() =>"
            " process.stdout.write(JSON.stringify({answers, fetched})));"
        )
        return self._run(script)

    def _photo(self, message_id="P1"):
        return [self.GROUP, {
            "key": {"id": message_id, "remoteJid": self.GROUP},
            "message": {"imageMessage": {"mimetype": "image/jpeg"}},
        }]

    def test_a_held_photo_is_fetched_and_typed(self):
        out = self._fetch([self._photo()], {
            "request_id": "r1", "chat": self.GROUP, "message_id": "P1",
        })

        assert out["fetched"] == ["P1"]
        assert out["answers"] == [{
            "type": "media_result", "request_id": "r1", "ok": True,
            "message_type": "image", "media_name": "aa.jpg",
            "media_mime": "image/jpeg", "media_bytes": 3, "media_error": None,
        }]

    def test_the_answer_decodes_as_the_staged_file(self):
        out = self._fetch([self._photo()], {
            "request_id": "r1", "chat": self.GROUP, "message_id": "P1",
        })

        decoded = proto.fetched_media(out["answers"][0])
        assert (decoded.staged_path, decoded.kind, decoded.error) == (
            "aa.jpg", "image", None)

    @pytest.mark.parametrize("payload", [
        {"request_id": "r1", "chat": GROUP, "message_id": "GONE"},
        {"request_id": "r1", "chat": "999@g.us", "message_id": "P1"},
    ])
    def test_a_message_not_held_for_that_chat_fetches_nothing(self, payload):
        out = self._fetch([self._photo()], payload)

        assert out["fetched"] == []
        assert out["answers"] == [
            {"type": "media_result", "request_id": "r1", "ok": False},
        ]
        assert proto.fetched_media(out["answers"][0]) is None

    def test_a_text_message_fetches_nothing(self):
        text = [self.GROUP, {
            "key": {"id": "T1", "remoteJid": self.GROUP},
            "message": {"conversation": "hello"},
        }]
        out = self._fetch([text], {
            "request_id": "r1", "chat": self.GROUP, "message_id": "T1",
        })

        assert out["fetched"] == []
        assert out["answers"][0]["ok"] is False


class TestAFrameIsHeldWhileTheLinkIsDown:
    """ISSUE-666: an inbound message arriving while the daemon link is down is
    held and sent after the next ``hello``, not dropped.

    Baileys has already acknowledged the message to WhatsApp by the time the
    sidecar forwards it, so nothing redelivers one the sidecar drops. A
    scheduler restart leaves a gap of several seconds with no socket, and every
    message in that gap used to be logged as reaching nobody and lost.

    Held in memory only, on the session directory's "no content on disk" rule:
    a scheduler restart is the common case and memory survives it. A frame
    is shifted out of the hold as it is written, so nothing is resent.
    """

    @staticmethod
    def _run(script: str):
        return TestTheSidecarsInboundMedia._run(script)

    PREAMBLE = (
        f"const m = require({json.dumps(str(PROGRAM))});"
        "const writes = [];"
        "const fake = () => ({ destroyed: false, write(raw) {"
        " writes.push(JSON.parse(raw.toString('utf8'))); } });"
    )

    def test_a_frame_held_while_down_is_sent_after_hello(self):
        out = self._run(
            self.PREAMBLE
            + "const link = new m.Link('unused'); let done = 0;"
            "const roster = link.hold(m.MSG_GROUP_ROSTER, {group_jid: 'g'});"
            "const held = link.hold(m.MSG_INBOUND, {message_id: 'M1'},"
            " () => { done += 1; });"
            "const before = done;"
            "link.socket = fake(); link.greet();"
            "process.stdout.write(JSON.stringify({roster, held, before, done,"
            " writes, left: link.held.length}));"
        )

        assert (out["roster"], out["held"]) == (False, False)
        assert out["before"] == 0
        assert [w["type"] for w in out["writes"]] == [
            proto.MSG_HELLO, proto.MSG_GROUP_ROSTER, proto.MSG_INBOUND]
        assert out["done"] == 1
        assert out["left"] == 0

    def test_a_frame_on_a_connecting_socket_is_not_written_ahead_of_hello(self):
        """``net.createConnection`` returns a socket that is not yet connected
        and not destroyed, so the old liveness test let a frame be written
        ahead of ``hello``. The daemon reads anything else first as a peer
        talking before introducing itself and drops the link, frame and all."""
        out = self._run(
            self.PREAMBLE
            + "const link = new m.Link('unused'); link.socket = fake();"
            "const sent = link.send(m.MSG_INBOUND, {message_id: 'M1'});"
            "const held = link.hold(m.MSG_INBOUND, {message_id: 'M2'});"
            "const early = writes.length; link.greet();"
            "process.stdout.write(JSON.stringify({sent, held, early, writes}));"
        )

        assert out["sent"] is False
        assert out["held"] is False
        assert out["early"] == 0
        assert [w.get("message_id") for w in out["writes"]] == [None, "M2"]

    def test_a_live_link_sends_at_once(self):
        out = self._run(
            self.PREAMBLE
            + "const link = new m.Link('unused'); link.socket = fake();"
            "link.greet(); let done = 0;"
            "const sent = link.hold(m.MSG_INBOUND, {message_id: 'M1'},"
            " () => { done += 1; });"
            "process.stdout.write(JSON.stringify({sent, done, writes,"
            " left: link.held.length}));"
        )

        assert out["sent"] is True
        assert out["done"] == 1
        assert [w["type"] for w in out["writes"]] == [
            proto.MSG_HELLO, proto.MSG_INBOUND]
        assert out["left"] == 0

    def test_a_half_closed_socket_holds_rather_than_writes(self):
        """The daemon's FIN makes the socket unwritable a few ticks before
        ``close`` destroys it; a write in that gap is lost."""
        out = self._run(
            self.PREAMBLE
            + "const link = new m.Link('unused'); link.socket = fake();"
            "link.greet(); link.socket.writable = false;"
            "const held = link.hold(m.MSG_INBOUND, {message_id: 'M1'});"
            "link.socket = fake(); link.greeted = false; link.greet();"
            "process.stdout.write(JSON.stringify({held,"
            " ids: writes.map((w) => w.message_id || w.type)}));"
        )

        assert out["held"] is False
        assert out["ids"] == [proto.MSG_HELLO, proto.MSG_HELLO, "M1"]

    def test_a_failed_receipt_is_held_too(self):
        """Baileys has consumed a status update by the time it is forwarded,
        and a lost ``failed`` leaves the ledger row at its accept-time state."""
        out = self._run(
            self.PREAMBLE
            + "const link = new m.Link('unused');"
            "const s = new m.Session(link);"
            "s.onReceipts([{key: {id: 'OUT1', fromMe: true}, update: {status: 0}}]);"
            "link.socket = fake(); link.greet();"
            "process.stdout.write(JSON.stringify(writes.slice(1)));"
        )

        assert [(f["type"], f["message_id"], f["status"]) for f in out] == [
            (proto.MSG_RECEIPT, "OUT1", "failed")]

    def test_a_roster_that_never_reaches_the_daemon_is_sent_again(self):
        """A group's first message fetches its roster only while the group is
        unknown, so a refused roster has to be forgotten, or the group's later
        messages arrive at a daemon that never registered the room."""
        out = self._run(
            self.PREAMBLE
            + "const link = new m.Link('unused');"
            "for (let i = 0; i < m.HOLD_LIMIT; i += 1)"
            " link.hold(m.MSG_INBOUND, {message_id: 'M' + i});"
            "const s = new m.Session(link);"
            "s.sendGroupRoster('1203@g.us', {metadata: {participants:"
            " [{id: '15551234567@s.whatsapp.net'}], subject: 'x'}}).then(() => process.stdout.write(JSON.stringify("
            "{known: s.groupRosters.has('1203@g.us')})));"
        )

        assert out["known"] is False

    def test_a_known_groups_roster_is_read_and_sent_again_when_asked(self):
        """What `fetch_roster` calls (#1403)."""
        out = self._run(
            self.PREAMBLE
            + "const link = new m.Link('unused'); const s = new m.Session(link);"
            "s.groupRosters.set('1203@g.us', new Map());"
            "s.sock = {user: {id: '15551230000@s.whatsapp.net'}, groupMetadata: async () => ({"
            "subject: 'x', participants: [{id: '15551234567@s.whatsapp.net'}]})};"
            "const ask = (jid) => s.chainInbound(() => s.sendGroupRoster(jid));"
            "Promise.resolve(ask(undefined)).then(() => ask('1203@g.us')).then(() =>"
            " s.chainInbound(() => process.stdout.write(JSON.stringify("
            "link.held.map((h) => [h.type, h.fields.group_jid])))));"
        )

        assert out == [[proto.MSG_GROUP_ROSTER, "1203@g.us"]]

    def test_an_empty_roster_is_not_sent(self):
        """A group's roster names at least the bot, so an empty one was not
        read; applied, it reads as the host leaving (#1367)."""
        out = self._run(
            self.PREAMBLE
            + "const link = new m.Link('unused'); const s = new m.Session(link);"
            "s.sock = {user: {id: '15551230000@s.whatsapp.net'}};"
            "const send = (participants) => s.sendGroupRoster('1203@g.us',"
            " {metadata: {participants, subject: 'x'}});"
            "send([]).then(() => { const empty = link.held.length;"
            " return send([{id: '15551230000@s.whatsapp.net'}]).then(() =>"
            " process.stdout.write(JSON.stringify({empty,"
            " bot_alone: link.held.length, complete: link.held[0].fields.complete}))); });"
        )

        assert out == {"empty": 0, "bot_alone": 1, "complete": True}

    def test_the_hold_is_bounded_by_count(self):
        """Past the limit a new frame is refused rather than an old one
        evicted: a group's roster is held ahead of its first message, and
        evicting from the front could drop the roster and keep the message."""
        out = self._run(
            self.PREAMBLE
            + "const link = new m.Link('unused'); const answers = [];"
            "for (let i = 0; i <= m.HOLD_LIMIT; i += 1)"
            " answers.push(link.hold(m.MSG_INBOUND, {message_id: 'M' + i}));"
            "link.socket = fake(); link.greet();"
            "process.stdout.write(JSON.stringify({limit: m.HOLD_LIMIT,"
            " refused: answers.filter((a) => a === null).length,"
            " ids: writes.slice(1).map((w) => w.message_id)}));"
        )

        assert out["refused"] == 1
        assert len(out["ids"]) == out["limit"]
        assert out["ids"][0] == "M0"
        assert out["ids"][-1] == f"M{out['limit'] - 1}"

    def test_a_frame_held_past_its_age_is_dropped(self):
        out = self._run(
            self.PREAMBLE
            + "const link = new m.Link('unused'); let now = 1000; let done = 0;"
            "link.now = () => now;"
            "link.hold(m.MSG_INBOUND, {message_id: 'OLD'}, () => { done += 1; });"
            "now += m.HOLD_MAX_AGE_MS + 1;"
            "link.hold(m.MSG_INBOUND, {message_id: 'NEW'});"
            "link.socket = fake(); link.greet();"
            "process.stdout.write(JSON.stringify({done,"
            " ids: writes.slice(1).map((w) => w.message_id)}));"
        )

        assert out["ids"] == ["NEW"]
        assert out["done"] == 0

    def test_the_age_bound_is_inside_the_daemons_orphan_window(self):
        """A held frame can name a staged media file, and the daemon's sweep
        unlinks any staged file older than ``MEDIA_ORPHAN_SECONDS``. A frame
        held longer than that would arrive naming a file already swept."""
        held_ms = int(_js_const("HOLD_MAX_AGE_MS").replace("_", ""))
        assert held_ms * 2 <= media.MEDIA_ORPHAN_SECONDS * 1000

    def test_handle_messages_holds_a_message_and_remembers_it_on_delivery(self):
        """Through the seam: ``handleMessages`` on a link with no socket, then
        a reconnect. ``rememberInbound`` runs when the frame is delivered, so
        a quote of the held message still resolves, and the frame decodes on
        the daemon's side."""
        chat = "15550001111@s.whatsapp.net"
        message = {
            "key": {"id": "H1", "remoteJid": chat},
            "message": {"conversation": "hello there"},
        }
        out = self._run(
            self.PREAMBLE
            + "const link = new m.Link('unused');"
            "const s = new m.Session(link);"
            f"s.handleMessages({{type: 'notify', messages: [{json.dumps(message)}]}})"
            ".then(() => {"
            f" const before = Boolean(m.recallInbound('H1', {json.dumps(chat)}));"
            " link.socket = fake(); link.greet();"
            f" const after = Boolean(m.recallInbound('H1', {json.dumps(chat)}));"
            " process.stdout.write(JSON.stringify({before, after,"
            "  frames: writes.slice(1)}));"
            "});"
        )

        assert out["before"] is False
        assert out["after"] is True
        assert [f["type"] for f in out["frames"]] == [proto.MSG_INBOUND]
        event = proto.inbound_event(out["frames"][0])
        assert (event.message_id, event.text) == ("H1", "hello there")


class TestAContactsMainPhone:
    """#1384: the key and the notice that say a number moved to another phone."""

    LID = "100000000000042@lid"

    @staticmethod
    def _run(script: str):
        return TestTheSidecarsInboundMedia._run(
            f"const m = require({json.dumps(str(PROGRAM))});" + script
        )

    def _fingerprint(self, stored: str, lid: str = LID):
        return self._run(
            "const asked = [];"
            "const keys = { async get(type, ids) { asked.push([type, ids]);"
            f" return {{ '100000000000042_1.0': {stored} }}; }} }};"
            f"m.senderKeyFingerprint(keys, {json.dumps(lid)}).then((key) =>"
            " process.stdout.write(JSON.stringify({key, asked})));"
        )

    def test_the_fingerprint_is_of_the_main_phones_key(self):
        """Device 0, under the LID: a linked computer has a key of its own."""
        out = self._fingerprint("Buffer.alloc(32, 7)", "100000000000042:3@lid")
        assert out["asked"] == [["identity-key", ["100000000000042_1.0"]]]
        assert out["key"] == hashlib.sha256(b"\x07" * 32).hexdigest()

    def test_the_type_byte_does_not_change_it(self):
        bare = self._fingerprint("Buffer.alloc(32, 7)")["key"]
        typed = self._fingerprint("Buffer.concat([Buffer.from([5]), Buffer.alloc(32, 7)])")["key"]
        assert typed == bare

    @pytest.mark.parametrize("stored,lid", [
        ("undefined", LID),
        ("Buffer.alloc(9)", LID),
        ("Buffer.alloc(32, 7)", "15551234567@s.whatsapp.net"),
        ("Buffer.alloc(32, 7)", ""),
    ])
    def test_what_names_no_key(self, stored, lid):
        assert self._fingerprint(stored, lid)["key"] == ""

    def test_a_key_store_that_throws_costs_the_key_and_not_the_message(self):
        out = self._run(
            "const keys = { async get() { throw new Error('gone'); } };"
            f"m.senderKeyFingerprint(keys, {json.dumps(self.LID)}).then((key) =>"
            " process.stdout.write(JSON.stringify({key})));"
        )
        assert out["key"] == ""

    def _notice(self, attrs, content=({"tag": "identity"},)):
        node = {"tag": "notification", "attrs": attrs, "content": list(content)}
        return self._run(
            "process.stdout.write(JSON.stringify({notice: m.identityNotice("
            f"{json.dumps(node)}, ['15550001111:9@s.whatsapp.net'], 1757000000000)}}));"
        )["notice"]

    def test_a_changed_main_phone_is_read_from_either_address(self):
        sent = {"type": "encrypt", "t": "1757000123"}
        assert self._notice({**sent, "from": "15551234567@s.whatsapp.net"}) == {
            "jid": "15551234567@s.whatsapp.net", "lid": "", "timestamp": 1757000123,
        }
        assert self._notice({**sent, "from": self.LID}) == {
            "jid": "", "lid": self.LID, "timestamp": 1757000123,
        }

    @pytest.mark.parametrize("attrs,content", [
        ({"type": "encrypt", "from": "15551234567:4@s.whatsapp.net"}, [{"tag": "identity"}]),
        ({"type": "encrypt", "from": "15550001111@s.whatsapp.net"}, [{"tag": "identity"}]),
        ({"type": "encrypt", "from": "s.whatsapp.net"}, [{"tag": "count"}]),
        ({"type": "devices", "from": "15551234567@s.whatsapp.net"}, [{"tag": "identity"}]),
        ({"type": "encrypt", "from": "120363000000000001@g.us"}, [{"tag": "identity"}]),
    ])
    def test_every_other_notification_is_not_one(self, attrs, content):
        """A linked computer, the bot's own account, a pre-key count, a device
        list, and a group."""
        assert self._notice(attrs, content) is None

    def test_the_notice_crosses_as_a_frame_the_daemon_reads(self):
        """Through the seam, with the number looked up from the LID."""
        out = self._run(
            "const writes = [];"
            "const link = new m.Link('unused'); link.socket = { destroyed: false,"
            " writable: true, write(raw) { writes.push(JSON.parse(raw.toString('utf8'))); } };"
            "link.greet(); const s = new m.Session(link);"
            "s.sock = { signalRepository: { lidMapping: {"
            " async getPNForLID() { return '15551234567:0@s.whatsapp.net'; } } } };"
            f"s.onIdentityNotice({{jid: '', lid: {json.dumps(self.LID)}, timestamp: 1757000123}})"
            ".then(() => process.stdout.write(JSON.stringify(writes.slice(1))));"
        )
        assert [frame["type"] for frame in out] == [proto.MSG_IDENTITY_CHANGED]
        change = proto.identity_change(out[0])
        assert (change.jid, change.lid) == ("15551234567@s.whatsapp.net", self.LID)
        assert int(change.changed_at.timestamp()) == 1757000123


    def test_an_opened_session_reports_both(self, tmp_path):
        """`open_` itself, against a stand-in library: the raw stanza handler
        is installed, and a message carries the key from the store it opened."""
        program = tmp_path / "index.js"
        program.write_text(PROGRAM.read_text())
        library = tmp_path / "node_modules" / "@whiskeysockets" / "baileys"
        library.mkdir(parents=True)
        (library / "package.json").write_text(
            '{"name": "@whiskeysockets/baileys", "type": "module", "main": "index.js"}'
        )
        (library / "index.js").write_text("""
import { EventEmitter } from 'node:events';
export const initAuthCreds = () => ({ registered: true });
export const BufferJSON = {
  replacer: (k, v) => v,
  reviver: (k, v) => (v && v.type === 'Buffer' ? Buffer.from(v.data) : v),
};
export const proto = { Message: { AppStateSyncKeyData: { fromObject: (v) => v } } };
export const makeCacheableSignalKeyStore = (keys) => keys;
export const makeWASocket = () => {
  globalThis.sock = {
    ev: new EventEmitter(), ws: new EventEmitter(),
    user: { id: '15550001111:9@s.whatsapp.net' },
    signalRepository: { lidMapping: {
      async getLIDForPN(jid, options) {
        globalThis.lookup = [jid, options];
        return '100000000000042:0@lid';
      },
    } },
  };
  return globalThis.sock;
};
""")
        session = tmp_path / "session"
        session.mkdir()
        (session / "identity-key-100000000000042_1.0.json").write_text(
            json.dumps({"type": "Buffer", "data": [7] * 32})
        )
        chat = "15551234567@s.whatsapp.net"
        message = {"key": {"id": "K1", "remoteJid": chat}, "message": {"conversation": "hi"}}
        node = {
            "tag": "notification", "content": [{"tag": "identity"}],
            "attrs": {"type": "encrypt", "from": chat, "t": "1757000123"},
        }
        out = TestTheLoggedOutBackoff._run(
            f"const m = require({json.dumps(str(program))});"
            "const writes = [];"
            "const link = new m.Link('unused'); link.socket = { destroyed: false,"
            " writable: true, write(raw) { writes.push(JSON.parse(raw.toString('utf8'))); } };"
            "link.greet(); const s = new m.Session(link);"
            "s.open_().then(async () => {"
            f" globalThis.sock.ws.emit('CB:notification', {json.dumps(node)});"
            f" globalThis.sock.ev.emit('messages.upsert', {{type: 'notify', messages: [{json.dumps(message)}]}});"
            " for (let i = 0; i < 200 && writes.length < 3; i++)"
            " await new Promise((done) => setTimeout(done, 5));"
            " process.stdout.write(JSON.stringify({writes: writes.slice(1),"
            " lookup: globalThis.lookup})); process.exit(0); });",
            session_dir=session,
        )
        notice, inbound = out["writes"]
        assert (notice["type"], notice["jid"]) == (proto.MSG_IDENTITY_CHANGED, chat)
        assert inbound["type"] == proto.MSG_INBOUND
        assert inbound["sender_key"] == hashlib.sha256(b"\x07" * 32).hexdigest()
        # The key was found through the mapping, which was not asked of WhatsApp.
        assert inbound["sender_lid"] == "" and out["lookup"] == [chat, {"useUSync": False}]

    def test_a_held_notice_outlives_the_messages_beside_it(self):
        """WhatsApp does not repeat it, and a message can be sent again."""
        out = self._run(
            "const writes = []; let now = 1000;"
            "const link = new m.Link('unused'); link.now = () => now;"
            "const s = new m.Session(link);"
            "for (let i = 0; i <= m.HOLD_LIMIT; i++) link.hold(m.MSG_INBOUND, {message_id: 'M' + i});"
            "s.onIdentityNotice({jid: '15551234567@s.whatsapp.net', lid: '', timestamp: 5})"
            ".then(() => { now += m.HOLD_MAX_AGE_MS + 1;"
            " link.socket = { destroyed: false, writable: true,"
            " write(raw) { writes.push(JSON.parse(raw.toString('utf8'))); } };"
            " link.greet();"
            " process.stdout.write(JSON.stringify(writes.slice(1).map((w) => w.type))); });"
        )
        assert out == [proto.MSG_IDENTITY_CHANGED]


class TestAClientVersionRefusalIsBounded:
    """WhatsApp refusing the client version must not become a login loop.

    The sidecar connected with the WhatsApp Web version constant Baileys
    ships. On 2026-12-01 WhatsApp stopped accepting the one 7.0.0-rc14
    carries and closed every handshake with 405. The sidecar read that as a
    transient close and reconnected three seconds later, about 13,000 times
    in 21 hours, with no alert. Now the version is read from WhatsApp Web
    itself before a socket opens, a 405 throws the read away so the next
    open reads again, and repeated refusals back off.

    Driven through `Session` with a stand-in daemon link, a captured
    `setTimeout` and a stand-in library, so no `node_modules` is needed.
    """

    _PRELUDE = (
        "const m = require({program});"
        "const sent = [];"
        "const link = {{greeted: true, send: (t, f) => {{"
        " sent.push(Object.assign({{type: t}}, f)); return true; }}}};"
        "const timers = [];"
        "global.setTimeout = (fn, ms) => {{ timers.push({{fn, ms}}); return timers.length; }};"
        "global.clearTimeout = () => {{}};"
        "const reads = [];"
        "const answers = [];"
        "const baileys = {{"
        "  DisconnectReason: {{loggedOut: 401, connectionReplaced: 440}},"
        "  fetchLatestWaWebVersion: async (options) => {{"
        "    reads.push(Boolean(options && options.signal));"
        "    return answers.length ? answers.shift()"
        "      : {{version: [2, 3000, 1], isLatest: true}}; }},"
        "}};"
        "const make = () => {{"
        "  const s = new m.Session(link);"
        "  s.start = async () => {{}};"
        "  return s;"
        "}};"
        "const close = (s, code) => {{ s.sock = {{}};"
        "  s.onConnection({{connection: 'close',"
        "  lastDisconnect: {{error: {{output: {{statusCode: code}}}}}}}}, baileys); }};"
        "const open = (s) => {{ s.sock = {{}}; s.onConnection({{connection: 'open'}}, baileys); }};"
    )

    def _go(self, tmp_path, body: str):
        session = tmp_path / "session"
        session.mkdir(exist_ok=True)
        script = (
            self._PRELUDE.format(program=json.dumps(str(PROGRAM)))
            + "(async () => {" + body + "})();"
        )
        return TestTheLoggedOutBackoff._run(script, session_dir=session)

    def test_repeated_refusals_back_off(self, tmp_path):
        out = self._go(tmp_path, (
            "const s = make();"
            "for (let i = 0; i < 8; i++) close(s, 405);"
            "process.stdout.write(JSON.stringify({delays: timers.map((t) => t.ms),"
            " sent, sock: s.sock, stopping: s.stopping,"
            " base: m.CLIENT_REFUSED_BASE_MS, max: m.CLIENT_REFUSED_MAX_MS,"
            " transient: m.TRANSIENT_RECONNECT_MS}));"
        ))

        delays = out["delays"]
        assert delays[0] == out["base"] > out["transient"]
        assert delays == sorted(delays)
        assert delays[1] == 2 * delays[0]
        assert delays[-1] == out["max"]
        # Still reconnecting: WhatsApp may take the next version it publishes.
        assert out["stopping"] is False
        # Dropped, so a send in the wait is answered `not_connected`
        # definitely rather than settling `unknown` on a dead socket.
        assert out["sock"] is None
        assert out["sent"][0]["type"] == "fatal"
        assert out["sent"][0]["reason"] == "client_refused"
        assert out["sent"][0]["permanent"] is False
        assert isinstance(out["sent"][0]["down_ms"], int)

    def test_an_open_starts_the_run_again(self, tmp_path):
        out = self._go(tmp_path, (
            "const s = make();"
            "close(s, 405); close(s, 405); close(s, 405); open(s); close(s, 405);"
            "process.stdout.write(JSON.stringify({delays: timers.map((t) => t.ms),"
            " base: m.CLIENT_REFUSED_BASE_MS}));"
        ))

        assert out["delays"][-1] == out["base"]

    def test_other_closes_start_at_the_transient_pace(self, tmp_path):
        out = self._go(tmp_path, (
            "const s = make(); close(s, 428);"
            "process.stdout.write(JSON.stringify({delays: timers.map((t) => t.ms),"
            " transient: m.TRANSIENT_RECONNECT_MS}));"
        ))

        assert out["delays"] == [out["transient"]]


class TestAClosedSessionIsReported:
    """Every close the sidecar reconnects from is reported, and bounded (#1008).

    A 428, 503 or 408 used to reconnect every three seconds with no frame at
    all, so the daemon kept reading `ready` and a day of them raised nothing.
    Each such close now sends a transient `disconnected` fatal carrying the
    close code and how long the session has been down, a reconnected daemon
    link hears the same, and the reconnect backs off from 3 s, doubling to
    five minutes, reset by an open. The daemon's half is
    `tests/test_whatsapp_baileys_session_down.py`.
    """

    _PRELUDE = TestAClientVersionRefusalIsBounded._PRELUDE
    _go = TestAClientVersionRefusalIsBounded._go

    def test_a_transient_close_is_reported_with_its_code_and_down_time(
        self, tmp_path,
    ):
        out = self._go(tmp_path, (
            "const s = make(); open(s);"
            "const t0 = Date.now(); close(s, 428);"
            "process.stdout.write(JSON.stringify({sent, t0,"
            " reason: m.FATAL_DISCONNECTED}));"
        ))

        frames = [f for f in out["sent"] if f["type"] == "fatal"]
        assert frames == [{
            "type": "fatal", "reason": out["reason"], "permanent": False,
            "status": 428, "down_ms": frames[0]["down_ms"],
        }]
        assert 0 <= frames[0]["down_ms"] < 5000

    def test_repeated_closes_back_off_to_a_bound(self, tmp_path):
        out = self._go(tmp_path, (
            "const s = make();"
            "for (let i = 0; i < 12; i++) close(s, 503);"
            "process.stdout.write(JSON.stringify({delays: timers.map((t) => t.ms),"
            " transient: m.TRANSIENT_RECONNECT_MS, max: m.TRANSIENT_RECONNECT_MAX_MS}));"
        ))

        delays = out["delays"]
        assert delays[0] == out["transient"]
        assert delays[1] == 2 * delays[0]
        assert delays == sorted(delays)
        assert delays[-1] == out["max"] == 300_000

    def test_an_open_resets_the_pace_and_the_down_time(self, tmp_path):
        out = self._go(tmp_path, (
            "const s = make();"
            "close(s, 503); close(s, 503); close(s, 503); open(s);"
            "const before = s.downSince; close(s, 503);"
            "process.stdout.write(JSON.stringify({delays: timers.map((t) => t.ms),"
            " before, transient: m.TRANSIENT_RECONNECT_MS}));"
        ))

        assert out["before"] is None
        assert out["delays"][-1] == out["transient"]

    def test_the_down_time_runs_from_the_first_close_of_a_run(self, tmp_path):
        out = self._go(tmp_path, (
            "const s = make(); open(s); close(s, 503);"
            "const first = s.downSince;"
            "close(s, 405); close(s, 503);"
            "process.stdout.write(JSON.stringify({first, last: s.downSince}));"
        ))

        assert out["first"] is not None
        assert out["last"] == out["first"]

    def test_the_down_time_ignores_a_wall_clock_step(self, tmp_path):
        """A guest clock stepped forward after a sleep must not report the
        sleep as down time; the daemon would alert at once."""
        out = self._go(tmp_path, (
            "const s = make(); let t = 1000; s.now = () => t;"
            "open(s); close(s, 428);"
            "const realNow = Date.now; Date.now = () => realNow() + 1_800_000;"
            "t += 2000; close(s, 428);"
            "process.stdout.write(JSON.stringify({sent}));"
        ))

        downs = [f["down_ms"] for f in out["sent"] if f["type"] == "fatal"]
        assert downs == [0, 2000]

    def test_a_reconnected_daemon_link_hears_a_run_in_progress(self, tmp_path):
        """A scheduler restarted mid-outage would otherwise read nothing from
        a sidecar whose session never opens again."""
        out = self._go(tmp_path, (
            "const s = make(); open(s); close(s, 503);"
            "sent.length = 0; s.announceReady();"
            "process.stdout.write(JSON.stringify({sent}));"
        ))

        assert [f["reason"] for f in out["sent"]] == ["disconnected"]
        assert out["sent"][0]["permanent"] is False
        assert isinstance(out["sent"][0]["down_ms"], int)

    def test_a_sidecar_that_never_closed_announces_nothing(self, tmp_path):
        out = self._go(tmp_path, (
            "const s = make(); s.announceReady();"
            "process.stdout.write(JSON.stringify({sent}));"
        ))

        assert out["sent"] == []

    def test_a_close_while_stopping_reports_nothing(self, tmp_path):
        out = self._go(tmp_path, (
            "const s = make(); open(s); s.stopping = true; close(s, 503);"
            "process.stdout.write(JSON.stringify({sent, timers: timers.length}));"
        ))

        assert [f for f in out["sent"] if f["type"] == "fatal"] == []
        assert out["timers"] == 0

    def test_the_reason_is_not_a_permanent_one(self):
        from istota.transport.whatsapp.baileys_bridge import (
            _PERMANENT_FATALS, FATAL_DISCONNECTED,
        )

        assert _js_string_const("FATAL_DISCONNECTED") == FATAL_DISCONNECTED
        assert FATAL_DISCONNECTED not in _PERMANENT_FATALS

    def test_the_live_version_is_read_once_and_kept(self, tmp_path):
        out = self._go(tmp_path, (
            "const s = make();"
            "answers.push({version: [2, 3000, 42], isLatest: true});"
            "const first = await s.waVersionFor(baileys, 0);"
            "const second = await s.waVersionFor(baileys, 1000);"
            "const later = await s.waVersionFor(baileys, m.WA_VERSION_MAX_AGE_MS + 1);"
            "process.stdout.write(JSON.stringify({first, second, later, reads}));"
        ))

        assert out["first"] == [2, 3000, 42]
        assert out["second"] == [2, 3000, 42]
        # Bounded by a deadline, and read again once the copy is old.
        assert out["reads"] == [True, True]
        assert out["later"] == [2, 3000, 1]

    def test_a_refusal_makes_the_next_open_read_again(self, tmp_path):
        out = self._go(tmp_path, (
            "const s = make();"
            "await s.waVersionFor(baileys, 0);"
            "close(s, 405);"
            "answers.push({version: [2, 3000, 77], isLatest: true});"
            "const after = await s.waVersionFor(baileys, 1000);"
            "process.stdout.write(JSON.stringify({after, reads: reads.length}));"
        ))

        assert out["reads"] == 2
        assert out["after"] == [2, 3000, 77]

    def test_a_failed_read_keeps_the_last_good_version_or_the_librarys(self, tmp_path):
        out = self._go(tmp_path, (
            "const s = make();"
            "answers.push({version: [2, 3000, 5], isLatest: false});"
            "const none = await s.waVersionFor(baileys, 0);"
            "answers.push({version: [2, 3000, 9], isLatest: true});"
            "await s.waVersionFor(baileys, 1);"
            "answers.push({version: 'junk', isLatest: true});"
            "const kept = await s.waVersionFor(baileys, m.WA_VERSION_MAX_AGE_MS + 2);"
            "const bare = make();"
            "const old = await bare.waVersionFor({DisconnectReason: {}}, 0);"
            "process.stdout.write(JSON.stringify({none: none ?? null,"
            " kept, old: old ?? null}));"
        ))

        # `isLatest: false` is the library handing back its own constant,
        # which is what WhatsApp refused: leave the version to the library.
        assert out["none"] is None
        assert out["kept"] == [2, 3000, 9]
        # A library without the reader still opens, on its own default.
        assert out["old"] is None

    def test_open_passes_the_version_to_the_socket(self):
        body = _js_body("async open_(")
        assert "this.waVersionFor(baileys" in body
        assert "version" in body.split("makeWASocket(", 1)[1]

    def test_a_shutdown_during_the_read_opens_nothing(self):
        body = _js_body("async open_(")
        read = body.index("this.waVersionFor(baileys")
        assert "if (this.stopping) return;" in body[read:body.index("makeWASocket(")]


def _handled_frames(messages, *, prepare: str = "") -> list[dict]:
    """The `inbound` frames `Session.handleMessages` builds for `messages`.

    A stand-in link captures what `hold` is given, and `prepare` runs against
    the session `s` first: a socket naming the paired account, a stubbed
    download, a roster already sent. No `node_modules` is needed.
    """
    script = (
        f"const m = require({json.dumps(str(PROGRAM))});"
        "const frames = [];"
        "const link = {greeted: true, send: () => true,"
        " hold: (t, f, delivered) => { frames.push(Object.assign({type: t}, f));"
        "  if (delivered) delivered(); return true; }};"
        "const s = new m.Session(link);"
        + prepare
        + f"s.handleMessages({{type: 'notify', messages: {json.dumps(messages)}}})"
        ".then(() => process.stdout.write(JSON.stringify(frames)));"
    )
    return TestTheSidecarsInboundMedia._run(script)


class TestAChangeToAnEarlierMessageIsSilent:
    """ISSUE-1214: a reaction, an edit or a deletion in the private chat.

    Baileys emits every decrypted stanza through `messages.upsert` before it
    turns a reaction, an edit or a delete into its own event, so all three
    reach `handleMessages`. The sidecar called them `unsupported`, and the
    daemon answered each with "that WhatsApp message type is not supported
    yet". The daemon already answers `reaction`, `edited` and `revoked` with
    silence (the Cloud normalizer's types); the sidecar now names them, and
    drops any other protocol message, which no person typed.
    """

    CHAT = "15551234567@s.whatsapp.net"

    REACTION = {"reactionMessage": {"key": {"id": "BOT1", "fromMe": True},
                                    "text": "\N{THUMBS UP SIGN}"}}
    REVOKE = {"protocolMessage": {"type": 0, "key": {"id": "U1"}}}
    EDIT = {"protocolMessage": {"type": 14, "key": {"id": "U1"},
                                "editedMessage": {"conversation": "fixed"}}}
    # A disappearing-messages setting changed by the contact.
    EPHEMERAL = {"protocolMessage": {"type": 3, "ephemeralExpiration": 86400}}

    def _frames(self, content, message_id="M1"):
        return _handled_frames([{
            "key": {"id": message_id, "remoteJid": self.CHAT},
            "message": content,
        }])

    @pytest.mark.parametrize(
        "content,expected",
        [
            (REACTION, "reaction"),
            # A reaction removed is a reaction with empty text.
            ({"reactionMessage": {"key": {"id": "BOT1"}, "text": ""}}, "reaction"),
            (REVOKE, "revoked"),
            (EDIT, "edited"),
        ],
    )
    def test_the_frame_names_the_change(self, content, expected):
        (frame,) = self._frames(content)

        assert frame["message_type"] == expected
        assert frame["text"] is None
        assert frame["unsupported_kind"] is None

    @pytest.mark.parametrize("content", [
        EPHEMERAL,
        {"pinInChatMessage": {"key": {"id": "U1"}, "type": 1}},
        {"keepInChatMessage": {"key": {"id": "U1"}}},
        {"pollUpdateMessage": {"pollCreationMessageKey": {"id": "P1"}}},
    ])
    def test_any_other_change_or_protocol_message_reaches_nobody(self, content):
        assert self._frames(content) == []

    def test_every_silent_type_is_one_the_daemon_answers_with_silence(self):
        from istota.transport.whatsapp import webhook

        kinds = TestTheSidecarsInboundMedia._call("m.SILENT_TYPES")

        assert set(kinds) == set(webhook.SILENT_TYPES)

    @pytest.mark.parametrize("content", [REACTION, REVOKE, EDIT])
    def test_the_private_chat_answers_none_of_them(self, tmp_path, content):
        from istota import db
        from istota.transport.whatsapp.webhook import handle_whatsapp_batch

        from . import test_whatsapp_media_precheck as staging

        (frame,) = self._frames(content)
        event = proto.inbound_event(frame)
        config = staging._config(tmp_path)
        staging._bind_identity(config.db_path, jid=self.CHAT)

        with db.get_db(config.db_path) as conn:
            (result,) = handle_whatsapp_batch(
                conn, config, [event], provider="baileys",
            )

        assert result.response_text is None
        assert result.disposition == frame["message_type"]


class TestAMentionOrAQuoteOnMediaIsRead:
    """ISSUE-1222: WhatsApp carries a message's mentions and its quote in
    `contextInfo` on whichever node holds the content, and the sidecar read
    only `extendedTextMessage`'s. A photo, a GIF or a voice note that named
    the bot or quoted it crossed with `mentions_bot: false`, no mentions and
    no quote, so the group's speech gate never saw it addressed."""

    GROUP = "120363000000000001@g.us"
    MEMBER = "15551234567@s.whatsapp.net"
    CHAT = "15551234567@s.whatsapp.net"
    # The paired account, as Baileys names it on the socket.
    PREPARE = (
        "s.sock = {user: {id: '15550000000:3@s.whatsapp.net', lid: '99999:3@lid'}};"
        f"s.groupRosters.set({json.dumps(GROUP)}, new Map());"
        "s.downloadMedia = async () => ({media_name: 'aa.jpg',"
        " media_mime: 'image/jpeg', media_bytes: 3, media_error: null});"
    )

    def _frame(self, content, *, group=True):
        key = ({"id": "G1", "remoteJid": self.GROUP, "participant": self.MEMBER}
               if group else {"id": "D1", "remoteJid": self.CHAT})
        (frame,) = _handled_frames(
            [{"key": key, "message": content}], prepare=self.PREPARE,
        )
        return frame

    @pytest.mark.parametrize("content", [
        {"imageMessage": {"mimetype": "image/jpeg",
                          "caption": "@99999 what plant is this?",
                          "contextInfo": {"mentionedJid": ["99999@lid"]}}},
        {"videoMessage": {"mimetype": "video/mp4", "gifPlayback": True,
                          "caption": "@99999 lol",
                          "contextInfo": {"mentionedJid": ["99999@lid"]}}},
    ])
    def test_a_mention_of_the_bot_on_a_caption_addresses_it(self, content):
        frame = self._frame(content)

        assert frame["mentions_bot"] is True
        assert frame["mentions"] == [
            {"token": "@99999", "jid": "", "lid": "", "bot": True},
        ]
        event = proto.inbound_event(frame)
        assert event.group.mentions_bot is True

    def test_a_voice_note_quoting_the_bot_carries_the_quote(self):
        frame = self._frame({"audioMessage": {
            "mimetype": "audio/ogg; codecs=opus", "ptt": True,
            "contextInfo": {"stanzaId": "BOTMSG1", "participant": "99999@lid"},
        }})

        assert frame["reply_to_message_id"] == "BOTMSG1"
        assert proto.inbound_event(frame).reply_to_message_id == "BOTMSG1"

    def test_a_photo_sent_as_a_reply_in_the_private_chat_carries_the_quote(self):
        frame = self._frame({"imageMessage": {
            "mimetype": "image/jpeg",
            "contextInfo": {"stanzaId": "BOTMSG2"},
        }}, group=False)

        assert frame["reply_to_message_id"] == "BOTMSG2"

    @pytest.mark.parametrize("content", [
        {"videoMessage": {"mimetype": "video/mp4", "caption": "look @88888",
                          "contextInfo": {"mentionedJid": ["88888@lid"]}}},
        # The document sits one level down, and so does its context.
        {"documentWithCaptionMessage": {"message": {"documentMessage": {
            "caption": "look @88888",
            "contextInfo": {"mentionedJid": ["88888@lid"]}}}}},
    ])
    def test_a_mention_in_an_unsupported_files_caption_is_listed(self, content):
        """An unsupported file's caption is recorded beside its stand-in, so
        its tokens need the names the daemon rewrites them to (ISSUE-601)."""
        frame = self._frame(content)

        assert frame["mentions"] == [
            {"token": "@88888", "jid": "", "lid": "88888@lid", "bot": False},
        ]

    def test_a_text_message_is_read_as_before(self):
        frame = self._frame({"extendedTextMessage": {
            "text": "@99999 hi",
            "contextInfo": {"mentionedJid": ["99999@lid"], "stanzaId": "Q1"},
        }})

        assert frame["mentions_bot"] is True
        assert frame["reply_to_message_id"] == "Q1"


class TestASendWhileTheSessionIsDownIsRefusedDefinitely:
    """ISSUE-1227: a send during a reconnect backoff reached `sendMessage` on
    the closed socket, Baileys threw `Connection Closed` (428) before writing
    anything, and the catch answered `definite: false`, so the ledger read
    "delivery unknown" for a message WhatsApp never received. `send` and
    `react` now refuse while the session is not open, which also covers a new
    socket that has not finished connecting. The closed socket itself is
    kept: dropping it would also drop the paired account's ids (`botIds`)
    and every late event `mine()` admits, for the whole backoff.
    """

    _PRELUDE = (
        "const m = require({program});"
        "const answers = []; global.setTimeout = () => 0;"
        "const link = {{greeted: true, send: (t, f) => {{"
        " answers.push(Object.assign({{type: t}}, f)); return true; }}, hold: () => true}};"
        "const s = new m.Session(link);"
        "const closed = new Error('Connection Closed'); closed.output = {{statusCode: 428}};"
        "const writes = [];"
        "const dead = {{sendMessage: async (to, c) => {{ writes.push(to); throw closed; }}}};"
        "const live = {{sendMessage: async (to, c) => {{ writes.push(to);"
        " return {{key: {{id: 'OUT1'}}, message: {{}}}}; }}}};"
        "const baileys = {{DisconnectReason: {{loggedOut: 401, connectionReplaced: 440}}}};"
        "const payload = {{request_id: 'r1', to: '1@s.whatsapp.net', text: 'hi',"
        " kind: 'service'}};"
    )

    def _go(self, tmp_path, body):
        session = tmp_path / "session"
        session.mkdir(exist_ok=True)
        script = self._PRELUDE.format(program=json.dumps(str(PROGRAM))) + body
        return TestTheLoggedOutBackoff._run(script, session_dir=session)

    @pytest.mark.parametrize("status", [428, 408, 500])
    def test_a_send_in_the_backoff_is_a_definite_not_connected(self, tmp_path, status):
        out = self._go(tmp_path, (
            "dead.user = {id: '15550000000:3@s.whatsapp.net', lid: '99999:3@lid'};"
            "s.sock = dead; s.open = true;"
            "s.onConnection({connection: 'close',"
            f" lastDisconnect: {{error: {{output: {{statusCode: {status}}}}}}}}}, baileys);"
            "answers.length = 0;"
            "s.send(payload).then(() => process.stdout.write(JSON.stringify("
            " {answers, writes, bot: s.botIds()})));"
        ))

        # The paired account is still known, so a mention in a message
        # already on the inbound chain still addresses the bot.
        assert out["bot"] == ["15550000000:3@s.whatsapp.net", "99999:3@lid"]
        assert out["writes"] == []
        assert out["answers"] == [{
            "type": "send_result", "request_id": "r1", "ok": False,
            "reason": "not_connected", "definite": True,
        }]

    def test_a_socket_that_has_not_opened_yet_refuses_too(self, tmp_path):
        out = self._go(tmp_path, (
            "s.sock = dead;"
            "s.send(payload).then(() => s.react({request_id: 'r2',"
            " to: '1@s.whatsapp.net', message_id: 'IN1', reaction: 'x'}))"
            ".then(() => process.stdout.write(JSON.stringify({answers, writes})));"
        ))

        assert out["writes"] == []
        assert [(a["request_id"], a["reason"], a["definite"]) for a in out["answers"]] == [
            ("r1", "not_connected", True), ("r2", "not_connected", True),
        ]

    def test_an_open_session_sends(self, tmp_path):
        out = self._go(tmp_path, (
            "s.sock = live;"
            "s.onConnection({connection: 'open'}, baileys); answers.length = 0;"
            "s.send(payload).then(() => process.stdout.write(JSON.stringify("
            " {answers, writes})));"
        ))

        assert out["writes"] == ["1@s.whatsapp.net"]
        assert out["answers"] == [{
            "type": "send_result", "request_id": "r1", "ok": True,
            "message_id": "OUT1",
        }]
