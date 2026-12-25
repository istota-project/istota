"""The Baileys bridge, against a real socket and a real fake sidecar.

Three groups of property, and each is here because it cannot be asserted by
reading:

**The credential.** The session directory is a full WhatsApp account — whoever
can read it can send and read as the paired number, with no second factor. So
the directory is 0700 whether it was just created or already existed, a
symlink at its name is refused rather than followed, and the socket is 0600
from the instant the inode exists rather than narrowed to it a moment later.

**The one-send contract.** `definite` is the single bit deciding `failed`
against `unknown` in the ledger, and this stage draws that line at
`writer.write`: above it the message provably never entered the socket, from
it onwards the bytes may be in the kernel buffer whatever happens next. Each
case here drives a real socket into the state it names and asserts on the
`sent_whatsapp` **row**, not on `bridge.send`'s return value — the return value
is what the ledger reads, so asserting it alone would pass against a ledger
that ignored it.

**The concurrency.** The reader must stay free while the worker waits for a
`send_result`, because the worker's own work can be a reply. The STOP case
below is the whole shape end to end: a message arrives, the worker applies it,
the acknowledgement goes back through the ledger and through `bridge.send`, and
the `send_result` answering it can only be read by the loop that is not
blocked.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import os
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

from istota import db
from istota.config import Config, UserConfig
from istota.transport.whatsapp import baileys_protocol as proto, outbound
from istota.transport.whatsapp import baileys_bridge as bridge_module
from istota.transport.whatsapp import inbound_spool
from istota.transport.whatsapp import webhook as webhook_module
from istota.transport.whatsapp._types import WhatsAppSendRequest
from istota.transport.whatsapp.baileys_bridge import (
    BaileysBridge,
    ensure_session_dir,
    harden_session_files,
)
from istota.transport.whatsapp.providers._types import (
    WhatsAppProviderAdapter,
    WhatsAppProviderCaps,
)

from .support.baileys_sidecar import FakeSidecar, SocketDir, mode_of, wait_for
from .support.whatsapp_config import build_whatsapp_config

USER = "alice"
USER_NUMBER = "+15551234567"
USER_JID = "15551234567@s.whatsapp.net"
BAILEYS = db.WHATSAPP_BAILEYS_PROVIDER

#: What the Baileys adapter declares. Restated rather than imported so this
#: file's ledger cases keep saying which capabilities they rest on; the
#: adapter's own answers are asserted in `tests/test_whatsapp_providers.py`.
BAILEYS_CAPS = WhatsAppProviderCaps(
    metered=False, has_service_window=False,
    supports_templates=False, delivery_receipts=True,
    address_field="jid", service_body_limit=4096, interactive_body_limit=4096, outbound_media=True,
)


@pytest.fixture(autouse=True)
def _short_shutdown_grace(monkeypatch):
    # No child here reads the socket, so the shutdown frame never ends one and every reap waited the 5s grace before SIGTERM.
    monkeypatch.setattr(bridge_module, "SHUTDOWN_GRACE_SECONDS", 0.1)


@pytest.fixture
def sockets():
    directory = SocketDir()
    yield directory
    directory.cleanup()


@pytest.fixture
def config(tmp_path) -> Config:
    path = tmp_path / "istota.db"
    db.init_db(path)
    return Config(
        db_path=path,
        temp_dir=tmp_path / "tmp",
        whatsapp=build_whatsapp_config(
            enabled=True, provider=BAILEYS,
            business_phone_number="+15551230000",
        ),
        users={USER: UserConfig()},
    )


def bind_user(config: Config) -> None:
    """A user enrolled under the Baileys adapter, as a first inbound leaves them."""
    with db.get_db(config.db_path) as conn:
        db.set_whatsapp_binding(
            conn, USER, bootstrap_phone_number=USER_NUMBER,
        )
        db.latch_whatsapp_jid(conn, USER, jid=USER_JID)


@pytest.fixture
async def bridge(config, sockets):
    """A started bridge over a session directory that holds a credential.

    **Seeded before `start()`, because every send case below models a paired
    sidecar.** `start()` reads the directory to decide whether this bridge is
    attached to a session that can send at all (ISSUE-506), and a deployment
    whose directory holds no auth state cannot — so an unseeded fixture here
    would be a bridge in one state answering as though it were in another,
    which is the fake-more-capable-than-the-thing failure
    `.claude/rules/testbed.md` keeps recording. The unpaired shape is its own
    subject in `tests/test_whatsapp_pairing_bridge.py`.

    0600 explicitly, because that is the mode the sidecar's own umask leaves —
    so `harden_session_files` finds nothing to narrow and the fixture is not
    exercising the repair path incidentally on its way to a send assertion.
    """
    sockets.session.mkdir(parents=True, exist_ok=True)
    creds = sockets.session / "creds.json"
    creds.write_text('{"me":"the paired device"}')
    creds.chmod(0o600)
    instance = BaileysBridge(
        config, socket_path=sockets.socket, session_dir=sockets.session,
        send_timeout=2.0,
    )
    await instance.start()
    try:
        yield instance
    finally:
        await instance.stop()


@pytest.fixture
async def sidecar(bridge, sockets):
    async with connected(bridge, sockets) as fake:
        yield fake


@contextlib.asynccontextmanager
async def connected(bridge, sockets, **kwargs):
    """A sidecar whose connection the bridge has actually accepted.

    `open_unix_connection` returns as soon as the kernel completes the connect,
    which is before the server's callback has run — so a test that sends
    immediately is racing the bridge's own `_writer` assignment, and would see
    a `definite` refusal for a link that was about to exist.
    """
    fake = FakeSidecar(sockets.socket)
    await fake.connect(**kwargs)
    if kwargs.get("hello", True) and kwargs.get("version") is None:
        await wait_for(lambda: bridge.status.connected is True)
    try:
        yield fake
    finally:
        await fake.close()


def baileys_adapter(bridge) -> WhatsAppProviderAdapter:
    """What Stage 6's `build_adapter` will return, built by hand.

    `send` is the bridge's own bound method, which is what makes the ledger
    cases below drive the real socket rather than a double.
    """
    return WhatsAppProviderAdapter(
        name="baileys", caps=BAILEYS_CAPS, parse_webhook=None,
        send=bridge.send, verify_signature=None,
    )


def use_bridge_as_adapter(monkeypatch, bridge) -> None:
    adapter = baileys_adapter(bridge)
    monkeypatch.setattr(outbound, "active_adapter", lambda config: adapter)


def ledger_row(config: Config, logical_key: str) -> sqlite3.Row:
    with db.get_db(config.db_path) as conn:
        return conn.execute(
            "SELECT * FROM sent_whatsapp WHERE logical_key = ?", (logical_key,),
        ).fetchone()


def inbound_line(**overrides) -> dict:
    payload = {
        "message_id": "BAE5F00D",
        "jid": USER_JID,
        "message_type": "text",
        "text": "check the backup",
        "timestamp": int(datetime.now(timezone.utc).timestamp()),
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# The session directory and the socket
# ---------------------------------------------------------------------------


class TestTheSessionDirectory:
    """A paired session is a full-account credential with no revocation."""

    def test_a_fresh_directory_is_private(self, sockets):
        path = ensure_session_dir(sockets.session)
        assert mode_of(path) == 0o700

    def test_an_existing_wide_directory_is_narrowed(self, sockets):
        """The case a `mkdir(mode=…)` cannot cover, and the one that happens.

        The mode argument applies only to a directory the call *creates*, so
        every run after the first would leave an operator's `mkdir -p` at
        whatever their umask produced.
        """
        sockets.session.mkdir(mode=0o777)
        os.chmod(sockets.session, 0o777)

        ensure_session_dir(sockets.session)

        assert mode_of(sockets.session) == 0o700

    def test_a_symlink_at_the_name_is_refused_rather_than_followed(self, sockets):
        """`O_NOFOLLOW` is what makes the mode land on the directory itself.

        Without it, `mkdir(exist_ok=True)` succeeds through a symlink and the
        chmod tightens whatever it points at, while the session is written
        somewhere the daemon never chose.
        """
        elsewhere = sockets.path / "elsewhere"
        elsewhere.mkdir()
        sockets.session.symlink_to(elsewhere)

        with pytest.raises(OSError):
            ensure_session_dir(sockets.session)

    def test_a_directory_owned_by_another_account_is_refused(self, sockets):
        """Private is not the same as ours, and 0700 is the case that hides it.

        The `fchmod` is skipped for a directory already at 0700, and with it
        the `EPERM` that is otherwise the only thing to notice another uid owns
        the path — so a planted 0700 directory is adopted in silence and a full
        WhatsApp account is paired into it. `session_dir` is operator-settable,
        so the parent is not always the daemon's own state directory.
        """
        sockets.session.mkdir(mode=0o700)
        real_fstat = os.fstat

        def foreign(fd):
            info = real_fstat(fd)
            return os.stat_result(
                (info.st_mode, info.st_ino, info.st_dev, info.st_nlink,
                 os.geteuid() + 1, info.st_gid, info.st_size,
                 int(info.st_atime), int(info.st_mtime), int(info.st_ctime))
            )

        with mock.patch.object(os, "fstat", foreign):
            with pytest.raises(PermissionError):
                ensure_session_dir(sockets.session)

    def test_a_file_at_the_name_is_refused(self, sockets):
        sockets.session.write_text("not a directory")
        with pytest.raises(NotADirectoryError):
            ensure_session_dir(sockets.session)

    def test_a_wide_session_file_is_narrowed_and_counted(self, sockets):
        """The backstop behind the child's umask.

        The sidecar creates these files, so the daemon cannot set their mode at
        birth. A non-zero count is what tells `doctor` the sidecar is running
        under a umask that is not this module's.
        """
        ensure_session_dir(sockets.session)
        creds = sockets.session / "creds.json"
        creds.write_text("{}")
        os.chmod(creds, 0o644)
        (sockets.session / "already-tight.json").write_text("{}")
        os.chmod(sockets.session / "already-tight.json", 0o600)

        narrowed, failed = harden_session_files(sockets.session)

        assert (narrowed, failed) == (1, 0)
        assert mode_of(creds) == 0o600

    def test_a_file_that_vanished_is_not_reported_as_an_exposure(self, sockets):
        """The two counts mean opposite things and neither may absorb the other.

        An entry gone between the listing and the stat is not a session file
        readable by other accounts, and one that could not be narrowed is not a
        file that was narrowed. An earlier version answered both with the same
        increment and the same alarming log line.
        """
        ensure_session_dir(sockets.session)
        (sockets.session / "creds.json").write_text("{}")
        os.chmod(sockets.session / "creds.json", 0o644)
        real_lstat = Path.lstat

        def vanishing(self):
            if self.name == "creds.json":
                raise FileNotFoundError(self)
            return real_lstat(self)

        with mock.patch.object(Path, "lstat", vanishing):
            narrowed, failed = harden_session_files(sockets.session)

        assert (narrowed, failed) == (0, 0)

    async def test_start_makes_the_directory_before_anything_can_pair(
        self, config, sockets
    ):
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
        )
        await instance.start()
        try:
            assert mode_of(sockets.session) == 0o700
        finally:
            await instance.stop()

    def test_the_default_is_in_the_state_directory_and_the_config_wins(
        self, config, tmp_path
    ):
        assert bridge_module.default_session_dir(config) == (
            Path(config.db_path).parent / "whatsapp" / bridge_module.SESSION_DIR_NAME
        )
        config.whatsapp.baileys.session_dir = str(tmp_path / "elsewhere")
        assert bridge_module.default_session_dir(config) == tmp_path / "elsewhere"


class TestTheSocket:
    async def test_the_inode_ends_up_private(self, bridge, sockets):
        assert mode_of(sockets.socket) == 0o600

    async def test_it_is_born_private_rather_than_narrowed_afterwards(
        self, config, sockets, monkeypatch
    ):
        """The end state is not the property; *when* it holds is.

        Between a default-permission create and a narrowing `chmod` there is a
        window in which another account on the host can connect, and a
        connection here is the right to send as this WhatsApp account. The
        assertion above cannot see that window — it passes just as happily
        against a wide umask followed by the chmod, which is what the negative
        control showed. So the mode is read from inside
        `asyncio.start_unix_server`'s own return, before the bridge's
        belt-and-braces `chmod` has run.
        """
        observed = {}
        real_start = asyncio.start_unix_server

        async def recording(*args, **kwargs):
            server = await real_start(*args, **kwargs)
            observed["at_creation"] = mode_of(sockets.socket)
            return server

        monkeypatch.setattr(asyncio, "start_unix_server", recording)
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
        )
        await instance.start()
        try:
            assert observed["at_creation"] == 0o600
        finally:
            await instance.stop()

    async def test_a_stale_socket_is_replaced(self, config, sockets):
        first = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
        )
        await first.start()
        # A crash: the listener goes away and the inode stays.
        first._server.close()
        assert sockets.socket.exists()

        second = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
        )
        await second.start()
        try:
            async with connected(second, sockets):
                pass
        finally:
            await second.stop()

    async def test_a_regular_file_at_the_path_is_refused_rather_than_deleted(
        self, config, sockets
    ):
        """Unlinking on a name collision would be this module deleting somebody
        else's data on the strength of a path."""
        sockets.socket.write_text("someone else's file")
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
        )
        with pytest.raises(FileExistsError):
            await instance.start()
        assert sockets.socket.read_text() == "someone else's file"

        # And `stop()` must not delete what `start()` just refused to touch.
        # Every caller wraps the pair in `try/finally`, so the cleanup path is
        # reached with the third party's file still there.
        await instance.stop()
        assert sockets.socket.read_text() == "someone else's file"

    async def test_an_over_long_path_is_refused_by_name(self, config, sockets):
        """`sun_path` is 104 bytes on macOS and the kernel's own error names
        neither the path nor the limit."""
        deep = sockets.path / ("x" * 90) / "wa.sock"
        instance = BaileysBridge(
            config, socket_path=deep, session_dir=sockets.session,
        )
        with pytest.raises(ValueError, match="too long"):
            await instance.start()

    async def test_stop_removes_the_socket(self, config, sockets):
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
        )
        await instance.start()
        await instance.stop()
        assert not sockets.socket.exists()

    async def test_a_second_sidecar_is_turned_away(self, bridge, sidecar, sockets):
        """Two sidecars on one paired session is two readers of one account,
        and whichever a send happened to reach would decide where the reply
        went."""
        intruder = FakeSidecar(sockets.socket)
        await intruder.connect(hello=False)

        await wait_for(lambda: bridge.status.rejected_connections == 1)
        with pytest.raises((EOFError, ConnectionError, asyncio.IncompleteReadError)):
            await intruder.next_message(timeout=1.0)
        await intruder.close()
        # The first sidecar is untouched.
        assert bridge.status.connected is True


class TestTheChildEnvironment:
    def test_the_sidecar_is_handed_no_credential_the_daemon_holds(
        self, config, sockets, monkeypatch
    ):
        """An allowlist rather than `os.environ` minus a pattern list.

        The daemon's environment carries the Claude token, the Nextcloud
        password, the forge tokens and the master Fernet key. A Node program
        that needs none of them is given none of them, so a new credential name
        nobody thought to filter is excluded by construction.
        """
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-cross")
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "master-key")
        monkeypatch.setenv("NC_PASS", "nextcloud-password")
        monkeypatch.setenv("PATH", "/usr/bin")
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            media_dir=sockets.session.parent / "whatsapp-media",
        )

        env = instance._child_env()

        assert set(env) == {
            "PATH", bridge_module.ENV_SOCKET, bridge_module.ENV_SESSION_DIR,
            bridge_module.ENV_MEDIA_DIR,
        } | ({"HOME"} if "HOME" in os.environ else set()) | (
            {"LANG"} if "LANG" in os.environ else set()
        ) | ({"LC_ALL"} if "LC_ALL" in os.environ else set()) | (
            {"TZ"} if "TZ" in os.environ else set()
        ) | ({"NODE_ENV"} if "NODE_ENV" in os.environ else set())
        assert env[bridge_module.ENV_SOCKET] == str(sockets.socket)
        assert env[bridge_module.ENV_SESSION_DIR] == str(sockets.session)
        # The sidecar exits 2 without this one, so a bridge that spawns a
        # sidecar has to hand it over — the three are one requirement.
        assert env[bridge_module.ENV_MEDIA_DIR] == str(
            sockets.session.parent / "whatsapp-media"
        )


# ---------------------------------------------------------------------------
# Version negotiation and malformed input
# ---------------------------------------------------------------------------


class TestTheHelloFrame:
    async def test_a_mismatched_version_drops_the_connection(self, bridge, sockets):
        """Carrying on would mean reading an older shape's fields out of a
        newer frame and resolving a principal from whatever came out."""
        fake = FakeSidecar(sockets.socket)
        await fake.connect(version=proto.PROTOCOL_VERSION + 1)

        await fake.wait_closed()
        await wait_for(lambda: bridge.status.connected is False)
        assert bridge.status.protocol_version is None
        await fake.close()

    async def test_a_first_line_that_is_not_hello_drops_the_connection(
        self, bridge, sockets
    ):
        fake = FakeSidecar(sockets.socket)
        await fake.connect(hello=False)
        await fake.say(proto.MSG_READY)

        await fake.wait_closed()
        await wait_for(lambda: bridge.status.connected is False)
        await fake.close()

    async def test_a_good_hello_records_the_version(self, bridge, sidecar):
        await wait_for(lambda: bridge.status.protocol_version == proto.PROTOCOL_VERSION)

    async def test_no_send_crosses_before_the_version_is_settled(
        self, bridge, sockets
    ):
        """The write direction of the guard `_accept_hello` makes in the read one.

        `_send`'s liveness gate is "is there a writer", so adopting the writer
        at accept means a v1 `send` line can be handed to a peer whose version
        is unknown — or to one that would be refused. A peer that connects and
        says nothing is exactly that state, held open indefinitely.
        """
        fake = FakeSidecar(sockets.socket)
        await fake.connect(hello=False)
        try:
            # `open_unix_connection` returns before the server callback has
            # run, so the accept is given a moment — otherwise the refusal
            # below would be "nothing has connected yet" rather than "this peer
            # has not introduced itself", and the case would pass either way.
            await asyncio.sleep(0.05)
            outcome = await bridge.send(
                WhatsAppSendRequest(to=USER_JID, text="hi", kind="service")
            )
            assert outcome.definite is True
            assert outcome.safe_reason == proto.REASON_NO_SIDECAR
            assert bridge.status.connected is False
            # And the line reached nobody. This is the half that discriminates:
            # the outcome alone is the same value an unaccepted connection
            # produces, while a peer that was handed a `send` has it to read.
            with pytest.raises(asyncio.TimeoutError):
                await fake.next_message(timeout=0.3)
        finally:
            await fake.close()


class TestMalformedLines:
    async def test_an_over_long_line_drops_the_connection(self, bridge, sidecar):
        """The one branch where the stream offset becomes unknown.

        `readline` past the `StreamReader` limit raises rather than returning,
        and the reader is then part-way through a line it cannot see the end
        of — so carrying on would parse the tail of one line as the head of the
        next. The connection is the only safe thing to discard.
        """
        await sidecar.write_raw(b"x" * (proto.MAX_LINE_BYTES + 8192) + b"\n")

        await wait_for(lambda: bridge.status.malformed_lines >= 1)
        await wait_for(lambda: bridge.status.connected is False)

    async def test_a_bad_line_is_counted_and_the_link_survives(self, bridge, sidecar):
        """The spec's rule: logged and dropped, with a run of them visible to
        `doctor` — which is what the counter is for."""
        await sidecar.write_raw(b"not json at all\n")
        await wait_for(lambda: bridge.status.malformed_lines == 1)

        await sidecar.say(proto.MSG_READY)
        await wait_for(lambda: bridge.status.ready is True)

    async def test_an_unreadable_event_is_dropped_rather_than_guessed_at(
        self, bridge, sidecar, monkeypatch
    ):
        """A message with no sender is not a message that can be attributed."""
        applied = []
        monkeypatch.setattr(
            webhook_module, "handle_whatsapp_batch",
            lambda *a, **k: applied.append(k) or [],
        )
        payload = inbound_line()
        payload.pop("jid")
        await sidecar.say(proto.MSG_INBOUND, **payload)

        await wait_for(lambda: bridge.status.malformed_lines == 1)
        assert applied == []

    async def test_an_unmodelled_receipt_status_is_dropped_quietly(
        self, bridge, sidecar, monkeypatch
    ):
        applied = []
        monkeypatch.setattr(
            webhook_module, "handle_whatsapp_batch",
            lambda *a, **k: applied.append(k) or [],
        )
        await sidecar.say(
            proto.MSG_RECEIPT, message_id="BAE5F00D", status="played",
            timestamp=int(datetime.now(timezone.utc).timestamp()),
        )
        await sidecar.say(proto.MSG_READY)

        await wait_for(lambda: bridge.status.ready is True)
        assert applied == []
        assert bridge.status.malformed_lines == 0


# ---------------------------------------------------------------------------
# Inbound
# ---------------------------------------------------------------------------


class TestTheInboundReceiver:
    async def test_it_names_baileys_as_the_provenance(
        self, bridge, sidecar, monkeypatch
    ):
        """Stage 4's explicit deferral, settled.

        The parameter defaults to `whatsapp_cloud` so every existing caller is
        unchanged, and the default fails loudly rather than silently — a
        receiver that forgets it claims Cloud provenance and every message it
        produces is gated out as `inactive_provider` on the Baileys deployment
        it is running on. It still has to be passed, and this is what says it
        was.
        """
        seen = {}

        def spy(conn, config, events, *, provider=db.WHATSAPP_LEGACY_PROVIDER,
                classified=None):
            seen["provider"] = provider
            seen["events"] = events
            return []

        monkeypatch.setattr(webhook_module, "handle_whatsapp_batch", spy)
        await sidecar.say(proto.MSG_INBOUND, **inbound_line())

        await wait_for(lambda: "provider" in seen)
        assert seen["provider"] == BAILEYS
        assert seen["events"][0].from_user.jid == USER_JID

    async def test_a_message_reaches_the_common_path_and_becomes_a_task(
        self, bridge, sidecar, config
    ):
        """End to end against a real database, with no seam in the middle.

        `handle_whatsapp_batch` is the same entry point Meta's signed webhook
        calls, so dedup, identity, the claim row and task creation are all
        common code exercised here rather than restated.
        """
        bind_user(config)
        await sidecar.say(proto.MSG_INBOUND, **inbound_line())

        def disposition():
            with db.get_db(config.db_path) as conn:
                row = conn.execute(
                    "SELECT disposition, user_id, task_id FROM processed_whatsapp "
                    "WHERE message_id = 'BAE5F00D'"
                ).fetchone()
            return row

        row = await wait_for(disposition)
        assert row["disposition"] == "task"
        assert row["user_id"] == USER
        assert row["task_id"] is not None

    async def test_an_unknown_sender_creates_nothing(self, bridge, sidecar, config):
        await sidecar.say(
            proto.MSG_INBOUND, **inbound_line(jid="15559990000@s.whatsapp.net")
        )
        await sidecar.say(proto.MSG_READY)
        await wait_for(lambda: bridge.status.ready is True)

        with db.get_db(config.db_path) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM processed_whatsapp"
            ).fetchone()[0] == 0

    async def test_the_transaction_is_retried_and_then_lost_loudly(
        self, bridge, sidecar, monkeypatch
    ):
        """The spec's error-handling rule: a database failure is parked and
        retried rather than dropped, and a run of failures is a counted,
        terminal loss rather than a silent one.

        The webhook answers 503 and lets Meta redeliver; nothing redelivers
        over a socket, so the retry is this side's.
        """
        monkeypatch.setattr(bridge_module, "INBOUND_RETRY_BASE_SECONDS", 0.001)
        attempts = []

        def always_fails(*args, **kwargs):
            attempts.append(1)
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(webhook_module, "handle_whatsapp_batch", always_fails)
        await sidecar.say(proto.MSG_INBOUND, **inbound_line())

        await wait_for(lambda: bridge.status.failed_events == 1)
        # Both halves, and the first is the one that discriminates: reading
        # the constant alone is true for `INBOUND_ATTEMPTS = 1`, i.e. for the
        # drop this case exists to refuse.
        assert len(attempts) > 1
        assert len(attempts) == bridge_module.INBOUND_ATTEMPTS

    async def test_a_transient_failure_is_survived(
        self, bridge, sidecar, monkeypatch
    ):
        monkeypatch.setattr(bridge_module, "INBOUND_RETRY_BASE_SECONDS", 0.001)
        attempts = []

        def flaky(*args, **kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise sqlite3.OperationalError("database is locked")
            return []

        monkeypatch.setattr(webhook_module, "handle_whatsapp_batch", flaky)
        await sidecar.say(proto.MSG_INBOUND, **inbound_line())

        await wait_for(lambda: bridge.status.inbound_applied == 1)
        assert bridge.status.failed_events == 0

    async def test_a_full_queue_drops_loudly_rather_than_blocking_the_reader(
        self, bridge, sidecar, monkeypatch
    ):
        """Back-pressure onto the reader would be a deadlock, not a slowdown.

        The worker's own work can be a reply, and a reply awaits a
        `send_result` only the reader can deliver — so a reader blocked on a
        full queue waits for a line it is itself responsible for reading.
        """
        monkeypatch.setattr(bridge, "_queue", asyncio.Queue(maxsize=1))
        bridge._queue.put_nowait((proto.MSG_INBOUND, inbound_line(), None))
        await sidecar.say(proto.MSG_INBOUND, **inbound_line(message_id="BAE5F00E"))

        await wait_for(lambda: bridge.status.dropped_events == 1)
        # Still reading.
        await sidecar.say(proto.MSG_READY)
        await wait_for(lambda: bridge.status.ready is True)
        # A dropped frame is not kept for a replay at the next start.
        assert inbound_spool.pending(bridge._spool_dir) == []


# ---------------------------------------------------------------------------
# Frames kept across a restart (ISSUE-669)
# ---------------------------------------------------------------------------


def _paired_bridge(config, sockets) -> BaileysBridge:
    sockets.session.mkdir(parents=True, exist_ok=True)
    creds = sockets.session / "creds.json"
    creds.write_text('{"me":"the paired device"}')
    creds.chmod(0o600)
    return BaileysBridge(
        config, socket_path=sockets.socket, session_dir=sockets.session,
        send_timeout=2.0,
    )


def _claims(config) -> list[tuple[str, str, int | None]]:
    with db.get_db(config.db_path) as conn:
        return [
            (row["message_id"], row["disposition"], row["task_id"])
            for row in conn.execute(
                "SELECT message_id, disposition, task_id FROM processed_whatsapp "
                "ORDER BY task_id"
            )
        ]


async def _runtime_shutdown(bridge) -> None:
    """What `AsyncRuntime._shutdown` does: cancel every task, then the hook."""
    bridge._worker.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await bridge._worker
    await bridge.stop()


class TestFramesSurviveARestart:
    async def test_a_frame_in_the_workers_hands_at_a_stop_is_applied_by_the_next_start(
        self, config, sockets, monkeypatch
    ):
        """The prod case: a turn mid-classify when the scheduler was told to stop.

        The first apply never commits (the process died under it), and the
        sidecar has already forgotten the frame, so only the spool has it.
        """
        bind_user(config)
        real_apply = webhook_module.handle_whatsapp_batch
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()
        release = mock.MagicMock()
        gate = threading.Event()

        def hangs(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            gate.wait(5.0)
            release()
            raise RuntimeError("the process is gone")

        monkeypatch.setattr(webhook_module, "handle_whatsapp_batch", hangs)
        first = _paired_bridge(config, sockets)
        await first.start()
        async with connected(first, sockets) as fake:
            await fake.say(proto.MSG_INBOUND, **inbound_line())
            await asyncio.wait_for(entered.wait(), timeout=5.0)
            await _runtime_shutdown(first)
        gate.set()
        await wait_for(lambda: release.called)
        assert _claims(config) == []
        assert len(inbound_spool.pending(first._spool_dir)) == 1

        monkeypatch.setattr(webhook_module, "handle_whatsapp_batch", real_apply)
        second = _paired_bridge(config, sockets)
        await second.start()
        try:
            assert second.status.replayed_events == 1
            async with connected(second, sockets):
                await wait_for(lambda: len(_claims(config)) == 1)
                [(message_id, disposition, task_id)] = _claims(config)
                assert (message_id, disposition) == ("BAE5F00D", "task")
                assert task_id is not None
                await wait_for(
                    lambda: inbound_spool.pending(second._spool_dir) == []
                )
        finally:
            await second.stop()

    async def test_an_applied_frame_leaves_nothing_to_replay(
        self, bridge, sidecar, config
    ):
        bind_user(config)
        await sidecar.say(proto.MSG_INBOUND, **inbound_line())
        await wait_for(lambda: bridge.status.inbound_applied == 1)
        await wait_for(lambda: inbound_spool.pending(bridge._spool_dir) == [])

    async def test_a_replayed_frame_that_was_applied_is_a_duplicate(
        self, config, sockets
    ):
        """The kill can land after the commit and before the spool removal."""
        bind_user(config)
        first = _paired_bridge(config, sockets)
        await first.start()
        async with connected(first, sockets) as fake:
            await fake.say(proto.MSG_INBOUND, **inbound_line())
            await wait_for(lambda: first.status.inbound_applied == 1)
        await first.stop()
        inbound_spool.write(first._spool_dir, proto.MSG_INBOUND, inbound_line())

        second = _paired_bridge(config, sockets)
        await second.start()
        try:
            async with connected(second, sockets):
                await wait_for(
                    lambda: inbound_spool.pending(second._spool_dir) == []
                )
            with db.get_db(config.db_path) as conn:
                tasks = conn.execute(
                    "SELECT COUNT(*) FROM tasks WHERE source_type = 'whatsapp'"
                ).fetchone()[0]
            assert tasks == 1
            assert len(_claims(config)) == 1
        finally:
            await second.stop()

    async def test_kept_frames_are_applied_before_anything_new(self, config, sockets):
        """The worker's order is the conversation's order, across a restart too."""
        bind_user(config)
        first = _paired_bridge(config, sockets)
        spool_dir = first._spool_dir
        spool_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        inbound_spool.write(
            spool_dir, proto.MSG_INBOUND,
            inbound_line(message_id="BAE5AAAA", text="first"),
        )
        await first.start()
        try:
            async with connected(first, sockets) as fake:
                await fake.say(
                    proto.MSG_INBOUND,
                    **inbound_line(message_id="BAE5BBBB", text="second"),
                )
                await wait_for(lambda: len(_claims(config)) == 2)
        finally:
            await first.stop()
        assert [claim[0] for claim in _claims(config)] == ["BAE5AAAA", "BAE5BBBB"]

    async def test_the_replay_waits_for_the_link_and_then_goes_ahead(
        self, config, sockets, monkeypatch
    ):
        """Bounded, so a sidecar that never dials does not hold the replay."""
        bind_user(config)
        monkeypatch.setattr(bridge_module, "REPLAY_LINK_WAIT_SECONDS", 0.3)
        first = _paired_bridge(config, sockets)
        first._spool_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        inbound_spool.write(first._spool_dir, proto.MSG_INBOUND, inbound_line())
        await first.start()
        try:
            await asyncio.sleep(0.1)
            assert _claims(config) == []
            await wait_for(lambda: len(_claims(config)) == 1)
        finally:
            await first.stop()

    async def test_a_kept_frame_saves_its_staged_file_from_the_sweep(
        self, config, sockets
    ):
        """The start-up sweep takes files past the orphan window, and a frame
        kept across a long stop can name one."""
        first = _paired_bridge(config, sockets)
        media_dir = first._media_dir
        media_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        first._spool_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        kept = media_dir / "kept-photo.jpg"
        orphan = media_dir / "orphan-photo.jpg"
        for path in (kept, orphan):
            path.write_bytes(b"x")
            old = path.stat().st_mtime - 3600
            os.utime(path, (old, old))
        inbound_spool.write(
            first._spool_dir, proto.MSG_INBOUND,
            inbound_line(message_type="image", media_name=kept.name),
        )
        first._load_spool()
        bridge_module.media_rules.prune_media_dir(media_dir)
        assert kept.exists()
        assert not orphan.exists()

    async def test_a_stop_during_the_replay_keeps_what_was_not_reached(
        self, config, sockets, monkeypatch
    ):
        """A second stop mid-replay costs nothing either: the frame in hand and
        everything behind it are still there for a third start."""
        bind_user(config)
        real_apply = webhook_module.handle_whatsapp_batch
        first = _paired_bridge(config, sockets)
        spool_dir = first._spool_dir
        spool_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        inbound_spool.write(spool_dir, proto.MSG_INBOUND, inbound_line(message_id="BAE5AAAA"))
        inbound_spool.write(spool_dir, proto.MSG_INBOUND, inbound_line(message_id="BAE5BBBB"))
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()
        gate = threading.Event()

        def hangs(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            gate.wait(5.0)
            raise RuntimeError("the process is gone")

        monkeypatch.setattr(webhook_module, "handle_whatsapp_batch", hangs)
        await first.start()
        async with connected(first, sockets):
            await asyncio.wait_for(entered.wait(), timeout=5.0)
            await _runtime_shutdown(first)
        gate.set()
        assert len(inbound_spool.pending(spool_dir)) == 2

        monkeypatch.setattr(webhook_module, "handle_whatsapp_batch", real_apply)
        third = _paired_bridge(config, sockets)
        await third.start()
        try:
            async with connected(third, sockets):
                await wait_for(lambda: len(_claims(config)) == 2)
                await wait_for(lambda: inbound_spool.pending(spool_dir) == [])
        finally:
            await third.stop()
        assert [claim[0] for claim in _claims(config)] == ["BAE5AAAA", "BAE5BBBB"]

    async def test_a_stop_after_the_file_was_placed_keeps_the_placed_file(
        self, config, sockets, monkeypatch
    ):
        """Staging moves the file into the inbox and unlinks the staged copy,
        so a replay that staged again would answer "media failed" for a photo
        already in the inbox. The kept frame carries the placement instead."""
        bind_user(config)
        first = _paired_bridge(config, sockets)
        first._media_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        staged = first._media_dir / "BAE5F00D-abc.jpg"
        staged.write_bytes(b"\xff\xd8\xff\xe0 a photo")
        placed: list = []

        def fake_stage(config_, media_dir, event, classified=None):
            staged.unlink()
            placed.append(event.message_id)
            return dataclasses.replace(
                event, media=dataclasses.replace(
                    event.media, staged_path="/Users/alice/inbox/whatsapp_photo.jpg",
                    attached_for_user=USER,
                ),
            )

        monkeypatch.setattr(bridge_module, "stage_inbound_media", fake_stage)
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()
        gate = threading.Event()

        def hangs(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            gate.wait(5.0)
            raise RuntimeError("the process is gone")

        monkeypatch.setattr(webhook_module, "handle_whatsapp_batch", hangs)
        frame = inbound_line(
            message_type="image", text=None, media_name=staged.name,
            media_mime="image/jpeg", media_bytes=staged.stat().st_size,
            media_kind="image",
        )
        await first.start()
        async with connected(first, sockets) as fake:
            await fake.say(proto.MSG_INBOUND, **frame)
            await asyncio.wait_for(entered.wait(), timeout=5.0)
            await _runtime_shutdown(first)
        gate.set()
        [kept] = inbound_spool.pending(first._spool_dir)
        assert kept.staged["media"]["attached_for_user"] == USER

        seen = []

        def records(conn, config_, events, **kwargs):
            seen.extend(events)
            return []

        monkeypatch.setattr(webhook_module, "handle_whatsapp_batch", records)
        second = _paired_bridge(config, sockets)
        await second.start()
        try:
            async with connected(second, sockets):
                await wait_for(lambda: len(seen) == 1)
        finally:
            await second.stop()
        assert placed == ["BAE5F00D"]
        assert seen[0].media.staged_path == "/Users/alice/inbox/whatsapp_photo.jpg"
        assert seen[0].media.error is None

    async def test_a_kept_frame_past_its_age_is_not_applied(self, config, sockets):
        bind_user(config)
        first = _paired_bridge(config, sockets)
        first._spool_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = inbound_spool.write(first._spool_dir, proto.MSG_INBOUND, inbound_line())
        old = path.stat().st_mtime - inbound_spool.SPOOL_MAX_AGE_SECONDS - 60
        os.utime(path, (old, old))
        await first.start()
        try:
            assert first.status.replayed_events == 0
            assert inbound_spool.pending(first._spool_dir) == []
        finally:
            await first.stop()
        assert _claims(config) == []

    async def test_a_bridge_without_the_spool_neither_keeps_nor_replays(
        self, config, sockets
    ):
        """What `istota whatsapp pair` builds: its session cannot answer."""
        bind_user(config)
        spool_dir = inbound_spool.default_spool_dir(config)
        spool_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        inbound_spool.write(spool_dir, proto.MSG_INBOUND, inbound_line(message_id="BAE5AAAA"))
        sockets.session.mkdir(parents=True, exist_ok=True)
        (sockets.session / "creds.json").write_text('{"me":"the paired device"}')
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            spool=False,
        )
        await instance.start()
        try:
            async with connected(instance, sockets) as fake:
                await fake.say(proto.MSG_INBOUND, **inbound_line(message_id="BAE5BBBB"))
                await wait_for(lambda: instance.status.inbound_applied == 1)
        finally:
            await instance.stop()
        assert [claim[0] for claim in _claims(config)] == ["BAE5BBBB"]
        assert len(inbound_spool.pending(spool_dir)) == 1

    async def test_a_full_spool_carries_the_frame_in_memory(
        self, bridge, sidecar, config, monkeypatch
    ):
        """The spool narrows a loss and never causes one."""
        bind_user(config)
        monkeypatch.setattr(inbound_spool, "SPOOL_MAX_ENTRIES", 0)
        await sidecar.say(proto.MSG_INBOUND, **inbound_line())
        await wait_for(lambda: bridge.status.inbound_applied == 1)
        assert [claim[0] for claim in _claims(config)] == ["BAE5F00D"]
        assert inbound_spool.pending(bridge._spool_dir) == []

    async def test_an_unreadable_frame_is_not_kept(self, bridge, sidecar):
        """Dropped for a reason that would recur, so a replay would drop it again."""
        payload = inbound_line()
        payload.pop("jid")
        await sidecar.say(proto.MSG_INBOUND, **payload)
        await wait_for(lambda: bridge.status.malformed_lines == 1)
        await wait_for(lambda: inbound_spool.pending(bridge._spool_dir) == [])


# ---------------------------------------------------------------------------
# The send round trip
# ---------------------------------------------------------------------------


class TestTheSendRoundTrip:
    async def test_a_send_crosses_and_its_result_comes_back(self, bridge, sidecar):
        task = asyncio.ensure_future(
            bridge.send(WhatsAppSendRequest(to=USER_JID, text="hi", kind="service"))
        )
        request = await sidecar.expect(proto.MSG_SEND)
        await sidecar.say(
            proto.MSG_SEND_RESULT, request_id=request["request_id"], ok=True,
            message_id="BAE5CAFE",
        )

        outcome = await asyncio.wait_for(task, timeout=2.0)
        assert request["to"] == USER_JID and request["text"] == "hi"
        assert outcome.message_id == "BAE5CAFE"

    async def test_the_ledger_settles_accepted(self, bridge, sidecar, config, monkeypatch):
        """Asserted on the row rather than on the return value.

        The return value is what the ledger reads; asserting it alone would
        pass against a ledger that ignored it.
        """
        bind_user(config)
        use_bridge_as_adapter(monkeypatch, bridge)
        task = asyncio.ensure_future(
            outbound.deliver_whatsapp(
                config, logical_key="task-result:1", user_id=USER, text="done",
            )
        )
        await sidecar.answer_send(message_id="BAE5CAFE")

        record = await asyncio.wait_for(task, timeout=5.0)
        row = ledger_row(config, "task-result:1")
        assert record.status == "accepted"
        assert row["status"] == "accepted" and row["meta_message_id"] == "BAE5CAFE"

    async def test_two_sends_are_matched_by_request_id_not_by_order(
        self, bridge, sidecar
    ):
        """A single long-lived connection multiplexes, so the correlation is
        the id. Answered in reverse to prove it is not positional."""
        first = asyncio.ensure_future(
            bridge.send(WhatsAppSendRequest(to=USER_JID, text="one", kind="service"))
        )
        request_one = await sidecar.expect(proto.MSG_SEND)
        second = asyncio.ensure_future(
            bridge.send(WhatsAppSendRequest(to=USER_JID, text="two", kind="service"))
        )
        request_two = await sidecar.expect(proto.MSG_SEND)

        await sidecar.say(
            proto.MSG_SEND_RESULT, request_id=request_two["request_id"], ok=True,
            message_id="SECOND",
        )
        await sidecar.say(
            proto.MSG_SEND_RESULT, request_id=request_one["request_id"], ok=True,
            message_id="FIRST",
        )

        assert (await asyncio.wait_for(first, timeout=2.0)).message_id == "FIRST"
        assert (await asyncio.wait_for(second, timeout=2.0)).message_id == "SECOND"
        assert request_one["request_id"] != request_two["request_id"]

    async def test_a_late_result_for_a_settled_send_is_dropped(
        self, bridge, sidecar
    ):
        """Re-settling a settled row is what `_TERMINAL_FOR_STATUS` refuses;
        the bridge must not offer it the chance."""
        await sidecar.say(
            proto.MSG_SEND_RESULT, request_id="nobody-is-waiting", ok=True,
            message_id="BAE5CAFE",
        )
        await sidecar.say(proto.MSG_READY)

        await wait_for(lambda: bridge.status.ready is True)
        assert bridge.status.malformed_lines == 0


class TestTheDefiniteLine:
    """Where `failed` stops and `unknown` starts, driven case by case."""

    async def test_no_sidecar_is_a_definite_failure(self, bridge, config, monkeypatch):
        """Nothing was written, so the message provably never left. Spending
        `unknown` here would cost an operator a row they can never resolve for
        a question whose answer is known."""
        bind_user(config)
        use_bridge_as_adapter(monkeypatch, bridge)

        record = await outbound.deliver_whatsapp(
            config, logical_key="task-result:2", user_id=USER, text="done",
        )

        assert record.status == "failed"
        assert ledger_row(config, "task-result:2")["status"] == "failed"

    async def test_a_permanent_fatal_refuses_definitely(
        self, bridge, sidecar, config, monkeypatch
    ):
        """"Sends refuse rather than silently dropping", and the refusal is
        definite because it happens above the socket."""
        bind_user(config)
        use_bridge_as_adapter(monkeypatch, bridge)
        await sidecar.say(proto.MSG_FATAL, reason="logged_out")
        await wait_for(lambda: bridge.status.fatal_is_permanent is True)

        record = await outbound.deliver_whatsapp(
            config, logical_key="task-result:3", user_id=USER, text="done",
        )

        assert record.status == "failed"

    async def test_a_dropped_connection_mid_send_settles_unknown(
        self, bridge, sidecar, config, monkeypatch
    ):
        """The line was written, so the bytes may be on WhatsApp's servers.
        Reporting `failed` for a message that arrived is the error the
        `unknown` state exists to avoid.

        **The row alone cannot tell this apart from the timeout below**, which
        is the next case: `sent_whatsapp` has no reason column, so both land on
        `unknown` and an inert `_fail_pending` would pass this by falling
        through to the send timeout. So the outcome's own `safe_reason` is
        asserted beside the row, and the elapsed time is required to be well
        inside `send_timeout`.
        """
        bind_user(config)
        use_bridge_as_adapter(monkeypatch, bridge)
        started = asyncio.get_running_loop().time()
        outcome_seen = []
        real_send = bridge.send

        async def watched(request):
            outcome = await real_send(request)
            outcome_seen.append(outcome)
            return outcome

        monkeypatch.setattr(bridge, "send", watched)
        use_bridge_as_adapter(monkeypatch, bridge)
        task = asyncio.ensure_future(
            outbound.deliver_whatsapp(
                config, logical_key="task-result:4", user_id=USER, text="done",
            )
        )
        await sidecar.expect(proto.MSG_SEND)
        await sidecar.drop()

        record = await asyncio.wait_for(task, timeout=5.0)
        elapsed = asyncio.get_running_loop().time() - started
        assert record.status == "unknown"
        assert ledger_row(config, "task-result:4")["status"] == "unknown"
        assert outcome_seen[0].safe_reason == proto.REASON_LINK_LOST
        assert elapsed < 2.0  # the fixture's send_timeout, not reached

    async def test_a_send_the_sidecar_never_answers_settles_unknown(
        self, bridge, sidecar, config, monkeypatch
    ):
        bind_user(config)
        use_bridge_as_adapter(monkeypatch, bridge)
        task = asyncio.ensure_future(
            outbound.deliver_whatsapp(
                config, logical_key="task-result:5", user_id=USER, text="done",
            )
        )
        await sidecar.expect(proto.MSG_SEND)

        record = await asyncio.wait_for(task, timeout=10.0)
        assert record.status == "unknown"

    async def test_a_definite_refusal_from_the_sidecar_settles_failed(
        self, bridge, sidecar, config, monkeypatch
    ):
        bind_user(config)
        use_bridge_as_adapter(monkeypatch, bridge)
        task = asyncio.ensure_future(
            outbound.deliver_whatsapp(
                config, logical_key="task-result:6", user_id=USER, text="done",
            )
        )
        await sidecar.answer_send(
            ok=False, definite=True, reason="not_on_whatsapp", error_code="404",
        )

        record = await asyncio.wait_for(task, timeout=5.0)
        assert record.status == "failed"
        assert ledger_row(config, "task-result:6")["error_code"] == "404"

    async def test_an_ambiguous_refusal_from_the_sidecar_settles_unknown(
        self, bridge, sidecar, config, monkeypatch
    ):
        bind_user(config)
        use_bridge_as_adapter(monkeypatch, bridge)
        task = asyncio.ensure_future(
            outbound.deliver_whatsapp(
                config, logical_key="task-result:7", user_id=USER, text="done",
            )
        )
        await sidecar.answer_send(ok=False, reason="timeout")

        record = await asyncio.wait_for(task, timeout=5.0)
        assert record.status == "unknown"

    async def test_send_never_raises_and_a_pre_write_escape_is_definite(
        self, bridge
    ):
        """The adapter contract, and the half the first version got backwards.

        `send` must not raise: a raise inside the claim-to-settle region
        settles the row `unknown` for a message that was never sent. But the
        catch-all answered `definite=False` unconditionally, which spends that
        same `unknown` on exactly the case it exists to avoid — every escape
        reaching it is above `writer.write`. The test pinned the wrong answer
        rather than catching it, which is why the assertion is inverted here
        and the mark is asserted rather than the constant.
        """
        class Exploding:
            def is_closing(self):
                raise RuntimeError("transport gone")

        bridge._writer = Exploding()
        outcome = await bridge.send(
            WhatsAppSendRequest(to=USER_JID, text="hi", kind="service")
        )

        assert outcome.definite is True
        assert outcome.safe_reason == proto.REASON_NOT_WRITTEN

    async def test_a_post_write_escape_stays_ambiguous(self, bridge, sidecar):
        """The other side of the same line, so the mark is what decides.

        Driven by making the *wait* explode after the line has gone out —
        `definite=True` here would report a message the sidecar may already
        have sent as one that never left.
        """
        real_wait_for = asyncio.wait_for
        calls = []

        async def exploding_wait(awaitable, timeout=None):
            # Three waits, in this order: the write lock, the drain, the
            # answer. The third is the first one past `writer.write`.
            calls.append(timeout)
            if len(calls) == 3:
                raise RuntimeError("the loop went away")
            return await real_wait_for(awaitable, timeout)

        with mock.patch.object(asyncio, "wait_for", exploding_wait):
            outcome = await bridge.send(
                WhatsAppSendRequest(to=USER_JID, text="hi", kind="service")
            )

        assert len(calls) == 3
        await sidecar.expect(proto.MSG_SEND)
        assert outcome.definite is False
        assert outcome.safe_reason == proto.REASON_LINK_LOST

    async def test_the_bound_method_satisfies_the_registry_contract(self, bridge):
        """`_contract_fault` refuses a synchronous `send` because one raises
        inside the claim-to-settle region. Stage 6 hands this exact object to
        the registry."""
        assert asyncio.iscoroutinefunction(bridge.send)


# ---------------------------------------------------------------------------
# Receipts, and the concurrency the whole design turns on
# ---------------------------------------------------------------------------


class TestReceipts:
    async def test_a_receipt_settles_the_row_it_names(
        self, bridge, sidecar, config, monkeypatch
    ):
        bind_user(config)
        use_bridge_as_adapter(monkeypatch, bridge)
        task = asyncio.ensure_future(
            outbound.deliver_whatsapp(
                config, logical_key="task-result:8", user_id=USER, text="done",
            )
        )
        await sidecar.answer_send(message_id="BAE5CAFE")
        await asyncio.wait_for(task, timeout=5.0)

        await sidecar.say(
            proto.MSG_RECEIPT, message_id="BAE5CAFE", status="delivered",
            timestamp=int(datetime.now(timezone.utc).timestamp()),
        )

        await wait_for(
            lambda: ledger_row(config, "task-result:8")["status"] == "delivered"
        )

    async def test_a_receipt_before_the_id_parks_and_drains(
        self, bridge, sidecar, config, monkeypatch
    ):
        """The `whatsapp_parked_status` machinery, reached over the socket.

        Baileys mints the id in its `send_result` just as Meta mints it in the
        send reply, so the race is the same one and the table is unchanged. The
        `send_result` is held back until the receipt has been applied, which is
        the state that produces it.
        """
        bind_user(config)
        use_bridge_as_adapter(monkeypatch, bridge)
        task = asyncio.ensure_future(
            outbound.deliver_whatsapp(
                config, logical_key="task-result:9", user_id=USER, text="done",
            )
        )
        request = await sidecar.expect(proto.MSG_SEND)

        # The receipt overtakes the id it names.
        await sidecar.say(
            proto.MSG_RECEIPT, message_id="BAE5CAFE", status="failed",
            error_code="500",
            timestamp=int(datetime.now(timezone.utc).timestamp()),
        )
        await wait_for(lambda: bridge.status.inbound_applied == 1)
        with db.get_db(config.db_path) as conn:
            parked = conn.execute(
                "SELECT COUNT(*) FROM whatsapp_parked_status"
            ).fetchone()[0]
        assert parked == 1

        await sidecar.say(
            proto.MSG_SEND_RESULT, request_id=request["request_id"], ok=True,
            message_id="BAE5CAFE",
        )
        await asyncio.wait_for(task, timeout=5.0)

        row = ledger_row(config, "task-result:9")
        assert row["status"] == "failed"
        assert row["error_code"] == "500"


class TestTheReaderStaysFree:
    async def test_a_reply_the_worker_is_waiting_on_still_lands(
        self, bridge, sidecar, config, monkeypatch
    ):
        """The deadlock this design exists to avoid, driven end to end.

        A STOP arrives; the worker applies it and then owes an acknowledgement,
        which goes through the ledger and back out through `bridge.send`. That
        send waits for a `send_result` only the read loop can deliver — so if
        the reader did the work instead of dispatching it, the acknowledgement
        would wait for a line nobody was reading.
        """
        bind_user(config)
        use_bridge_as_adapter(monkeypatch, bridge)
        await sidecar.say(
            proto.MSG_INBOUND, **inbound_line(text="STOP", message_id="BAE5F00F")
        )

        request = await sidecar.expect(proto.MSG_SEND, timeout=10.0)
        await sidecar.say(
            proto.MSG_SEND_RESULT, request_id=request["request_id"], ok=True,
            message_id="BAE5ACK",
        )

        def settled():
            row = ledger_row(config, "opt-out:BAE5F00F")
            return row if row is not None and row["status"] != "pending" else None

        row = await wait_for(settled, timeout=10.0)
        assert row["status"] == "accepted"
        assert row["meta_message_id"] == "BAE5ACK"
        with db.get_db(config.db_path) as conn:
            assert db.get_whatsapp_binding(conn, USER).opted_out_at is not None


class TestTheSupervisor:
    async def test_no_argv_supervises_nothing(self, bridge):
        """The Ansible shape: the sidecar is its own systemd unit, so the
        bridge listens and supervises nothing. Passing an argv is the
        `istota serve` shape."""
        assert bridge._supervisor is None
        assert bridge.status.listening is True

    async def test_a_sidecar_that_exits_is_restarted(self, config, sockets, monkeypatch):
        monkeypatch.setattr(bridge_module, "RESPAWN_BASE_SECONDS", 0.001)
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            sidecar_argv=("/bin/sh", "-c", "exit 3"),
        )
        await instance.start()
        try:
            await wait_for(lambda: instance.status.restarts >= 2, timeout=5.0)
        finally:
            await instance.stop()

    async def test_a_permanent_fatal_stops_the_respawn_loop(
        self, config, sockets, monkeypatch
    ):
        """A logged-out session comes back only from `istota whatsapp pair`, so
        respawning burns a process every few seconds and changes nothing."""
        monkeypatch.setattr(bridge_module, "RESPAWN_BASE_SECONDS", 0.001)
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            sidecar_argv=("/bin/sh", "-c", "sleep 30"),
        )
        await instance.start()
        try:
            async with connected(instance, sockets) as fake:
                await fake.say(proto.MSG_FATAL, reason="logged_out")
                await wait_for(lambda: instance.status.fatal_is_permanent is True)
                await wait_for(lambda: instance._supervisor.done(), timeout=5.0)
        finally:
            await instance.stop()

    async def test_the_child_gets_the_umask_that_makes_session_files_private(
        self, config, sockets, monkeypatch
    ):
        """The mechanism, not just its backstop.

        `harden_session_files` narrows a stray file afterwards and is covered;
        the thing that decides the mode at birth is the child's umask, and a
        credential property whose backstop is tested and whose mechanism is not
        is the wrong way round. The spawn already sets `cwd` to the session
        directory, so a child creating a file there is the whole probe.
        """
        monkeypatch.setattr(bridge_module, "RESPAWN_BASE_SECONDS", 0.01)
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            sidecar_argv=("/bin/sh", "-c", "touch creds.json; sleep 30"),
        )
        await instance.start()
        try:
            written = sockets.session / "creds.json"
            await wait_for(written.exists, timeout=5.0)
            assert mode_of(written) == 0o600
        finally:
            await instance.stop()

    async def test_the_child_cannot_print_into_the_daemons_log(
        self, config, sockets, capfd
    ):
        """Inherited stdio is a route into the journal this module cannot gate.

        Baileys' own logger is chatty about JIDs and message bodies, and the
        daemon's stdout is the rotating log the admin Logs pane reads back — so
        the never-log rule would hold for every `logger` call here and be
        bypassed entirely by the child. `capfd` captures at the file
        descriptor, which is what a subprocess writes to.
        """
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            sidecar_argv=(
                "/bin/sh", "-c",
                "echo LEAKEDJID; echo LEAKEDERR >&2; sleep 30",
            ),
        )
        capfd.readouterr()
        await instance.start()
        try:
            await asyncio.sleep(0.3)
        finally:
            await instance.stop()

        captured = capfd.readouterr()
        assert "LEAKEDJID" not in captured.out
        assert "LEAKEDERR" not in captured.err

    async def test_a_long_lived_child_resets_the_backoff(
        self, config, sockets, monkeypatch
    ):
        """Monotonic doubling is the wrong shape for a rare crash.

        Without a reset a sidecar that crashes once a day reaches the ceiling
        after six crashes and stays there for the life of the process, so every
        later crash costs a full minute of unreachability rather than a second.
        The tight crash-loop case, which is the one the existing test drives,
        cannot see this because its child never runs long enough to qualify.
        """
        monkeypatch.setattr(bridge_module, "RESPAWN_BASE_SECONDS", 0.01)
        monkeypatch.setattr(bridge_module, "RESPAWN_RESET_SECONDS", 0.05)
        # The backoff delay is a local in the supervisor loop, so the only way
        # to observe it is the sleep it is passed to. The test-side poller
        # sleeps 0.005, well under the base, so the supervisor's are the ones
        # at or above it.
        delays = []
        real_sleep = asyncio.sleep

        async def recording(delay, *args, **kwargs):
            delays.append(delay)
            return await real_sleep(delay, *args, **kwargs)

        monkeypatch.setattr(asyncio, "sleep", recording)
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            sidecar_argv=("/bin/sh", "-c", "sleep 0.2"),
        )
        await instance.start()
        try:
            await wait_for(lambda: instance.status.restarts >= 3, timeout=8.0)
        finally:
            await instance.stop()

        # The outage watcher's own interval sleep is not a backoff.
        backoffs = [
            d for d in delays
            if bridge_module.RESPAWN_BASE_SECONDS <= d
            and d != bridge_module.SESSION_DOWN_CHECK_SECONDS
        ]
        assert len(backoffs) >= 3
        # Every child outlived the reset bar, so none of them is a continuing
        # fault and the delay never leaves the floor. Monotonic doubling gives
        # 0.01, 0.02, 0.04 here.
        assert max(backoffs) == pytest.approx(bridge_module.RESPAWN_BASE_SECONDS)

    async def test_a_transient_fatal_leaves_the_loop_alone(self, bridge, sidecar):
        await sidecar.say(proto.MSG_FATAL, reason="connection_closed")
        await wait_for(lambda: bridge.status.fatal_reason == "connection_closed")
        assert bridge.status.fatal_is_permanent is False

    async def test_an_unrecorded_backoff_is_latched_from_the_second_frame(
        self, bridge, sidecar
    ):
        """ISSUE-501's surface. The sidecar reports a run it could not record
        on a *second* `fatal`, because the first one's position is load-bearing
        — it has to leave before any filesystem work, which on a hung mount
        could block for ever. So the pair arrives as False then True, and this
        drives both frames rather than only the one carrying the field."""
        await sidecar.say(proto.MSG_FATAL, reason="logged_out", permanent=True)
        await wait_for(lambda: bridge.status.fatal_is_permanent is True)
        assert bridge.status.fatal_run_unrecorded is False

        await sidecar.say(
            proto.MSG_FATAL,
            reason="logged_out", permanent=True, run_unrecorded=True,
        )
        await wait_for(lambda: bridge.status.fatal_run_unrecorded is True)

    async def test_a_ready_clears_the_unrecorded_latch(self, bridge, sidecar):
        """It is a fact about the session that just died, so a session that
        opens must not leave `doctor` reporting it for the life of the process
        — the same rule that clears `fatal_reason` and the permanent latch."""
        await sidecar.say(
            proto.MSG_FATAL,
            reason="logged_out", permanent=True, run_unrecorded=True,
        )
        await wait_for(lambda: bridge.status.fatal_run_unrecorded is True)

        await sidecar.say(proto.MSG_READY)
        await wait_for(lambda: bridge.status.ready is True)

        assert bridge.status.fatal_run_unrecorded is False

    async def test_a_frame_that_does_not_claim_it_clears_it(self, bridge, sidecar):
        """Overwritten per frame, exactly as `fatal_reason` is, so the two
        always describe the same frame rather than one of them being a
        high-water mark the other contradicts."""
        await sidecar.say(
            proto.MSG_FATAL,
            reason="logged_out", permanent=True, run_unrecorded=True,
        )
        await wait_for(lambda: bridge.status.fatal_run_unrecorded is True)

        await sidecar.say(proto.MSG_FATAL, reason="bad_session", permanent=True)
        await wait_for(lambda: bridge.status.fatal_reason == "bad_session")

        assert bridge.status.fatal_run_unrecorded is False

    async def test_a_non_boolean_claim_is_not_taken_as_one(self, bridge, sidecar):
        """`is True`, not truthiness. The payload is JSON off a socket, and
        every other flag on this frame is read the same way."""
        await sidecar.say(
            proto.MSG_FATAL,
            reason="logged_out", permanent=True, run_unrecorded="yes",
        )
        await wait_for(lambda: bridge.status.fatal_is_permanent is True)

        assert bridge.status.fatal_run_unrecorded is False

    async def test_stop_asks_before_it_insists(self, config, sockets):
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
        )
        await instance.start()
        async with connected(instance, sockets) as fake:
            stopping = asyncio.ensure_future(instance.stop())

            message = await fake.expect(proto.MSG_SHUTDOWN)
            assert message["type"] == proto.MSG_SHUTDOWN
            await asyncio.wait_for(stopping, timeout=5.0)


class TestTheQrPayload:
    async def test_it_reaches_the_callback_and_no_log(self, config, sockets, caplog):
        """A QR is the pairing credential for the whole account: anything that
        scans it is linked as a device. It is never logged, at any level."""
        seen = []
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            on_qr=seen.append,
        )
        await instance.start()
        try:
            async with connected(instance, sockets) as fake:
                with caplog.at_level("DEBUG"):
                    await fake.say(proto.MSG_QR, qr="2@SECRETPAIRINGPAYLOAD==")
                    await wait_for(lambda: len(seen) == 1)
        finally:
            await instance.stop()

        assert seen == ["2@SECRETPAIRINGPAYLOAD=="]
        assert "SECRETPAIRINGPAYLOAD" not in caplog.text

    async def test_an_async_callback_is_scheduled_rather_than_dropped(
        self, config, sockets
    ):
        """A coroutine object is truthy, raises nothing, and loses the QR.

        Stage 6's `istota whatsapp pair` is a plausible `async def` caller, and
        the only trace of the loss would be a `RuntimeWarning` that `logging`
        never surfaces — for the credential that pairs the whole account.
        """
        seen = []

        async def collect(value):
            seen.append(value)

        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            on_qr=collect,
        )
        await instance.start()
        try:
            async with connected(instance, sockets) as fake:
                await fake.say(proto.MSG_QR, qr="2@SECRETPAIRINGPAYLOAD==")
                await wait_for(lambda: len(seen) == 1)
        finally:
            await instance.stop()

        assert seen == ["2@SECRETPAIRINGPAYLOAD=="]

    async def test_with_no_callback_it_says_so_without_its_contents(
        self, bridge, sidecar, caplog
    ):
        with caplog.at_level("DEBUG"):
            await sidecar.say(proto.MSG_QR, qr="2@SECRETPAIRINGPAYLOAD==")
            await sidecar.say(proto.MSG_READY)
            await wait_for(lambda: bridge.status.ready is True)

        assert "SECRETPAIRINGPAYLOAD" not in caplog.text
        assert "qr_offered" in caplog.text


class TestAQrMeansTheSessionIsUnpaired:
    """A sidecar offering a code holds no registered credential (ISSUE-552).

    `start()` is the only other place the bridge learns the directory is
    unpaired, and it reads the disk once. On the reported outage the scheduler
    had started hours before `creds.json` was emptied, so the latch was clear
    for the fifteen hours the sidecar spent offering codes nobody saw, and any
    send in that span would have reached `writer.write` and settled `unknown`.
    """

    async def test_a_qr_with_no_window_open_refuses_later_sends_definitely(
        self, bridge, sidecar, config, monkeypatch
    ):
        bind_user(config)
        use_bridge_as_adapter(monkeypatch, bridge)
        assert bridge.status.session_unpaired is False

        await sidecar.say(proto.MSG_QR, qr="2@SECRETPAIRINGPAYLOAD==")
        await wait_for(lambda: bridge.status.session_unpaired is True)

        record = await outbound.deliver_whatsapp(
            config, logical_key="task-result:552", user_id=USER, text="done",
        )

        assert record.status == "failed"
        assert ledger_row(config, "task-result:552")["status"] == "failed"

    async def test_a_ready_after_the_qr_lifts_it(self, bridge, sidecar):
        """The control: a code that was scanned is a session that is up."""
        await sidecar.say(proto.MSG_QR, qr="2@SECRETPAIRINGPAYLOAD==")
        await wait_for(lambda: bridge.status.session_unpaired is True)

        await sidecar.say(proto.MSG_READY)
        await wait_for(lambda: bridge.status.ready is True)

        assert bridge.status.session_unpaired is False


class TestWhatALogLineMaySay:
    async def test_a_refused_message_is_not_logged_with_its_text(
        self, bridge, sidecar, config, caplog
    ):
        """A JID is `<number>@s.whatsapp.net` with the subscriber's number in
        plain digits, and the rotating app log is read back by the admin Logs
        pane."""
        with caplog.at_level("DEBUG"):
            await sidecar.say(
                proto.MSG_INBOUND,
                **inbound_line(jid="15559990000@s.whatsapp.net", text="my medication"),
            )
            await sidecar.say(proto.MSG_READY)
            await wait_for(lambda: bridge.status.ready is True)

        assert "my medication" not in caplog.text
        assert "15559990000" not in caplog.text


@pytest.fixture
def frozen_stamp(monkeypatch):
    """One fixed UTC second for `_reset_destination`'s stamp.

    A collision between two resets is a real state and a one-second window, so
    a test that waits for the clock to produce one either never gets it or
    gets it intermittently. Only `now` is replaced; the class is otherwise the
    real one, since `strftime` is what formats the result.
    """
    fixed = datetime(2026, 9, 13, 20, 45, 12, tzinfo=timezone.utc)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed if tz is None else fixed.astimezone(tz)

    monkeypatch.setattr(bridge_module, "datetime", _Frozen)
    return fixed


class TestTheSessionReset:
    """Moving a dead session aside so the sidecar can offer a code again.

    A logged-out session is the one state nothing in the deployment could
    recover from: `useMultiFileAuthState` finds a registered account on disk
    and attempts a login rather than emitting a QR, so the only thing that
    could clear the state is the one thing that cannot happen while the file
    is there. The remedy was "delete a full-account credential directory by
    hand, as root", composed under time pressure on a host where WhatsApp is
    already down (ISSUE-496).

    Every case here is about a guard rather than about the rename. The rename
    is three lines; what makes it safe is that nothing else holds the
    directory when it happens, that a live session can never reach it, and
    that it cannot be asked for twice.
    """

    async def test_a_live_session_is_never_reset(self, config, sockets):
        """The gate. A reset on a session that is merely unreachable throws
        away a credential that was about to come back on its own."""
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            sidecar_argv=("/bin/sh", "-c", "sleep 30"),
        )
        await instance.start()
        marker = sockets.session / "creds.json"
        marker.write_text("{}")
        try:
            with pytest.raises(
                bridge_module.SessionResetRefused, match="no permanent fault",
            ):
                await instance.reset_session()
            assert marker.exists()
        finally:
            await instance.stop()

    async def test_a_bridge_that_owns_no_sidecar_refuses(self, config, sockets):
        """The external-unit shape. The bridge listens and supervises nothing
        there, so it cannot establish that the unit's own sidecar has stopped
        — and moving a directory a second Baileys client still holds is the
        corruption every other guard in this module exists to prevent."""
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
        )
        await instance.start()
        try:
            async with connected(instance, sockets) as fake:
                await fake.say(proto.MSG_FATAL, reason="logged_out")
                await wait_for(lambda: instance.status.fatal_is_permanent is True)
                with pytest.raises(
                    bridge_module.SessionResetRefused, match="does not run the WhatsApp sidecar",
                ):
                    await instance.reset_session()
        finally:
            await instance.stop()

    async def test_a_dead_session_moves_aside_and_the_sidecar_comes_back(
        self, config, sockets, monkeypatch,
    ):
        """The whole flow: the credential survives as a sibling, the directory
        the sidecar reopens is fresh and private, the latch is cleared and
        supervision is running again so a code can arrive."""
        monkeypatch.setattr(bridge_module, "RESPAWN_BASE_SECONDS", 0.001)
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            sidecar_argv=("/bin/sh", "-c", "sleep 30"),
        )
        await instance.start()
        (sockets.session / "creds.json").write_text('{"me":"dead"}')
        try:
            async with connected(instance, sockets) as fake:
                await fake.say(proto.MSG_FATAL, reason="logged_out")
                await wait_for(lambda: instance.status.fatal_is_permanent is True)
                moved = await instance.reset_session()

            assert moved.parent == sockets.session.parent
            assert moved.name.startswith(sockets.session.name + ".")
            assert (moved / "creds.json").read_text() == '{"me":"dead"}'

            assert sockets.session.is_dir()
            assert list(sockets.session.iterdir()) == []
            assert mode_of(sockets.session) == 0o700

            assert instance.status.fatal_is_permanent is False
            assert instance.status.fatal_reason is None
            assert instance._supervisor is not None
            assert not instance._supervisor.done()
        finally:
            await instance.stop()

    async def test_the_child_is_gone_before_the_directory_moves(
        self, config, sockets, monkeypatch,
    ):
        """The single-writer property, asserted at the moment it matters.

        Asserting the child is dead *after* `reset_session` returns would pass
        against an implementation that renamed first and reaped second, which
        is a directory moved out from under a live Baileys client — exactly
        the auth-state corruption `istota whatsapp pair` refuses a whole
        running daemon to avoid. So the probe rides on the rename itself.
        """
        monkeypatch.setattr(bridge_module, "RESPAWN_BASE_SECONDS", 0.001)
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            sidecar_argv=("/bin/sh", "-c", "sleep 30"),
        )
        await instance.start()
        await wait_for(lambda: instance._process is not None, timeout=5.0)
        child = instance._process
        assert child is not None

        alive_at_rename = []
        real_rename = os.rename

        def recording(src, dst, *args, **kwargs):
            alive_at_rename.append(child.returncode is None)
            return real_rename(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "rename", recording)
        try:
            async with connected(instance, sockets) as fake:
                await fake.say(proto.MSG_FATAL, reason="logged_out")
                await wait_for(lambda: instance.status.fatal_is_permanent is True)
                await instance.reset_session()
            assert alive_at_rename == [False]
        finally:
            monkeypatch.setattr(os, "rename", real_rename)
            await instance.stop()

    async def test_the_reset_happens_once_per_bridge(
        self, config, sockets, monkeypatch,
    ):
        """ISSUE-497 established that a sidecar restart drops and rebuilds a
        link WhatsApp watches for churn, and that the cost is invisible from
        our side. Once per pairing incident is fine; a caller that can ask
        again on the next fatal is a retry loop against that, so the bound is
        a property of the primitive rather than of whoever calls it."""
        monkeypatch.setattr(bridge_module, "RESPAWN_BASE_SECONDS", 0.001)
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            sidecar_argv=("/bin/sh", "-c", "sleep 30"),
        )
        await instance.start()
        try:
            async with connected(instance, sockets) as fake:
                await fake.say(proto.MSG_FATAL, reason="logged_out")
                await wait_for(lambda: instance.status.fatal_is_permanent is True)
                await instance.reset_session()

            await wait_for(lambda: instance.status.connected is False, timeout=5.0)
            async with connected(instance, sockets) as fake:
                await fake.say(proto.MSG_FATAL, reason="logged_out")
                await wait_for(lambda: instance.status.fatal_is_permanent is True)
                with pytest.raises(
                    bridge_module.SessionResetRefused, match="already moved its session aside",
                ):
                    await instance.reset_session()
        finally:
            await instance.stop()

    async def test_the_moved_directory_never_overwrites_an_earlier_one(
        self, config, sockets, monkeypatch, frozen_stamp,
    ):
        """The stamp is one second wide, so two resets can want one name — and
        what stands at that name is the only copy of an earlier credential.

        **The clock is frozen, and without that this case asserts nothing.**
        Written against the real one it passed with the collision-probing loop
        deleted, because the second that elapsed between arranging the
        occupied directory and performing the reset gave the two a different
        stamp and there was no collision to survive.
        """
        monkeypatch.setattr(bridge_module, "RESPAWN_BASE_SECONDS", 0.001)
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            sidecar_argv=("/bin/sh", "-c", "sleep 30"),
        )
        await instance.start()
        (sockets.session / "creds.json").write_text("first")
        occupied = instance._reset_destination()
        occupied.mkdir()
        (occupied / "creds.json").write_text("earlier")
        try:
            async with connected(instance, sockets) as fake:
                await fake.say(proto.MSG_FATAL, reason="logged_out")
                await wait_for(lambda: instance.status.fatal_is_permanent is True)
                moved = await instance.reset_session()
            assert moved != occupied
            assert (occupied / "creds.json").read_text() == "earlier"
            assert (moved / "creds.json").read_text() == "first"
        finally:
            await instance.stop()

    async def test_a_supervisor_that_will_not_stop_refuses(
        self, config, sockets, monkeypatch,
    ):
        """The refusal the single-writer property actually rests on.

        `_await_child_or_fatal` nulls `_process` itself on the exit arm, so a
        supervisor sleeping out its backoff between respawns presents no
        process at all and the liveness check below it sees nothing wrong.
        Falling through would clear the latch and start a second supervisor
        while the first is still sleeping; it wakes, reads the cleared latch
        and spawns a sidecar into the directory the new one is pairing into.
        """
        monkeypatch.setattr(bridge_module, "RESPAWN_BASE_SECONDS", 0.001)
        monkeypatch.setattr(bridge_module, "RESET_SETTLE_SECONDS", 0.05)
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            sidecar_argv=("/bin/sh", "-c", "sleep 30"),
        )
        await instance.start()
        (sockets.session / "creds.json").write_text("held")
        try:
            async with connected(instance, sockets) as fake:
                await fake.say(proto.MSG_FATAL, reason="logged_out")
                await wait_for(lambda: instance.status.fatal_is_permanent is True)
                # The state the defect actually lives in: a loop sleeping out
                # its backoff, with **no process** — `_await_child_or_fatal`
                # nulls `_process` on the exit arm, so the liveness check
                # below the supervisor guard sees nothing wrong and waves it
                # through. Leaving the real process in place instead makes
                # that second guard fire and the case passes without the one
                # under test, which is what the control on it showed.
                child, instance._process = instance._process, None
                stuck = asyncio.ensure_future(asyncio.sleep(30))
                instance._supervisor = stuck
                try:
                    with pytest.raises(
                        bridge_module.SessionResetRefused, match="supervisor did not stop",
                    ):
                        await instance.reset_session()
                finally:
                    stuck.cancel()
                    instance._process = child

            assert (sockets.session / "creds.json").read_text() == "held"
            assert instance.status.fatal_is_permanent is True
            assert instance._reset_used is False
        finally:
            instance._supervisor = None
            await instance.stop()

    async def test_a_bridge_that_is_stopping_refuses(
        self, config, sockets, monkeypatch,
    ):
        """`stop()` cancels the supervisor and reaps concurrently, so the two
        would race for the same child and the same directory."""
        monkeypatch.setattr(bridge_module, "RESPAWN_BASE_SECONDS", 0.001)
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            sidecar_argv=("/bin/sh", "-c", "sleep 30"),
        )
        await instance.start()
        (sockets.session / "creds.json").write_text("held")
        try:
            async with connected(instance, sockets) as fake:
                await fake.say(proto.MSG_FATAL, reason="logged_out")
                await wait_for(lambda: instance.status.fatal_is_permanent is True)
                instance._stopping = True
                with pytest.raises(
                    bridge_module.SessionResetRefused, match="bridge is stopping",
                ):
                    await instance.reset_session()
                instance._stopping = False
            assert (sockets.session / "creds.json").read_text() == "held"
        finally:
            await instance.stop()

    async def test_nothing_to_move_recreates_the_directory_and_answers_none(
        self, config, sockets, monkeypatch,
    ):
        """A `bad_session` fatal on a deployment whose directory somebody has
        already removed by hand. Recreating it is the whole of what that
        needs, and `None` is what says no credential was set aside — which is
        what the caller renders instead of naming a path that does not
        exist."""
        monkeypatch.setattr(bridge_module, "RESPAWN_BASE_SECONDS", 0.001)
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            sidecar_argv=("/bin/sh", "-c", "sleep 30"),
        )
        await instance.start()
        try:
            async with connected(instance, sockets) as fake:
                await fake.say(proto.MSG_FATAL, reason="bad_session")
                await wait_for(lambda: instance.status.fatal_is_permanent is True)
                shutil.rmtree(sockets.session)
                assert await instance.reset_session() is None

            assert sockets.session.is_dir()
            assert mode_of(sockets.session) == 0o700
            assert instance.status.fatal_is_permanent is False
            assert not [
                entry for entry in sockets.session.parent.iterdir()
                if entry.name.startswith(sockets.session.name + ".")
            ]
        finally:
            await instance.stop()

    async def test_a_new_directory_that_cannot_be_made_puts_the_old_one_back(
        self, config, sockets, monkeypatch,
    ):
        """`ensure_session_dir` raises rather than degrading, by its own
        docstring, and by then the credential has already moved — so an
        unguarded raise leaves the reset half-applied while the caller reports
        that the session could not be moved aside, which is the opposite of
        what happened."""
        monkeypatch.setattr(bridge_module, "RESPAWN_BASE_SECONDS", 0.001)
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            sidecar_argv=("/bin/sh", "-c", "sleep 30"),
        )
        await instance.start()
        (sockets.session / "creds.json").write_text("the only copy")

        def refuse(path):
            raise PermissionError("no")

        try:
            async with connected(instance, sockets) as fake:
                await fake.say(proto.MSG_FATAL, reason="logged_out")
                await wait_for(lambda: instance.status.fatal_is_permanent is True)
                monkeypatch.setattr(bridge_module, "ensure_session_dir", refuse)
                with pytest.raises(PermissionError):
                    await instance.reset_session()

            assert (sockets.session / "creds.json").read_text() == "the only copy"
            assert not [
                entry for entry in sockets.session.parent.iterdir()
                if entry.name.startswith(sockets.session.name + ".")
            ]
        finally:
            monkeypatch.undo()
            await instance.stop()

    async def test_a_restore_that_also_fails_names_where_the_credential_went(
        self, config, sockets, monkeypatch,
    ):
        """The one failure where a path has to reach a human: the credential
        is no longer where the operator left it and nothing else names where
        it went. Its own exception type rather than a refusal, because the two
        ask opposite things of whoever catches them."""
        monkeypatch.setattr(bridge_module, "RESPAWN_BASE_SECONDS", 0.001)
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            sidecar_argv=("/bin/sh", "-c", "sleep 30"),
        )
        await instance.start()
        (sockets.session / "creds.json").write_text("the only copy")

        real_rename = os.rename

        def one_way(src, dst, *args, **kwargs):
            if Path(dst) == sockets.session:
                raise PermissionError("no restore")
            return real_rename(src, dst, *args, **kwargs)

        def refuse(path):
            raise PermissionError("no")

        try:
            async with connected(instance, sockets) as fake:
                await fake.say(proto.MSG_FATAL, reason="logged_out")
                await wait_for(lambda: instance.status.fatal_is_permanent is True)
                monkeypatch.setattr(bridge_module, "ensure_session_dir", refuse)
                monkeypatch.setattr(os, "rename", one_way)
                with pytest.raises(bridge_module.SessionResetIncomplete) as caught:
                    await instance.reset_session()

            monkeypatch.undo()
            moved = caught.value.moved_to
            assert (moved / "creds.json").read_text() == "the only copy"
            assert str(moved) in str(caught.value)
        finally:
            monkeypatch.undo()
            await instance.stop()

    async def test_a_session_that_recovers_while_we_wait_is_not_moved(
        self, config, sockets, monkeypatch,
    ):
        """The gates are answered before two awaits and re-read after them.

        During those the read loop can dispatch a `ready`, which clears the
        latch — and renaming on the strength of the stale answer moves the
        session directory of a session that has just come back. Driven through
        the reap rather than through a real `ready` because the window is what
        is under test, not the route into it; everything after this point is
        synchronous, so closing it here closes it completely.
        """
        monkeypatch.setattr(bridge_module, "RESPAWN_BASE_SECONDS", 0.001)
        instance = BaileysBridge(
            config, socket_path=sockets.socket, session_dir=sockets.session,
            sidecar_argv=("/bin/sh", "-c", "sleep 30"),
        )
        await instance.start()
        (sockets.session / "creds.json").write_text("recovered")
        try:
            async with connected(instance, sockets) as fake:
                await fake.say(proto.MSG_FATAL, reason="logged_out")
                await wait_for(lambda: instance.status.fatal_is_permanent is True)

                real_reap = instance._reap_process

                async def recover_mid_reap():
                    await real_reap()
                    instance._status.fatal_is_permanent = False
                    instance._permanent_fatal.clear()

                monkeypatch.setattr(instance, "_reap_process", recover_mid_reap)
                with pytest.raises(
                    bridge_module.SessionResetRefused, match="recovered while",
                ):
                    await instance.reset_session()

            assert (sockets.session / "creds.json").read_text() == "recovered"
            assert instance._reset_used is False
        finally:
            monkeypatch.undo()
            await instance.stop()


class TestGroupFrames:
    """Multiplayer D6 and D14 over the real socket: a roster frame reaches the
    common path in order, and a host leaving is answered with a leave frame."""

    GROUP = "120363000000000001@g.us"
    GUEST = "15559990000@s.whatsapp.net"

    def _roster(self, members, *, added_by=""):
        return dict(
            group_jid=self.GROUP, subject="Family", added_by=added_by,
            bot_present=True,
            participants=[{"jid": jid, "lid": ""} for jid in members],
        )

    async def test_a_roster_frame_registers_the_group(self, bridge, sidecar, config):
        bind_user(config)
        await sidecar.say(proto.MSG_GROUP_ROSTER, **self._roster([USER_JID, self.GUEST]))

        def room():
            with db.get_db(config.db_path) as conn:
                return db.resolve_room_token(conn, "whatsapp", self.GROUP)

        assert await wait_for(room)

    async def test_a_notice_of_a_new_phone_holds_the_number(self, bridge, sidecar, config):
        """#1384: nobody has written yet, and nothing goes to the number."""
        bind_user(config)
        with db.get_db(config.db_path) as conn:
            db.latch_whatsapp_jid(conn, "alice", jid=USER_JID)
        await sidecar.say(
            proto.MSG_IDENTITY_CHANGED, jid=USER_JID, lid="",
            timestamp=int(time.time()) + 5,
        )

        def held():
            with db.get_db(config.db_path) as conn:
                return db.get_whatsapp_binding(conn, "alice").held_at

        assert await wait_for(held)

    async def test_the_host_leaving_writes_a_leave_frame(self, bridge, sidecar, config):
        bind_user(config)
        await sidecar.say(proto.MSG_GROUP_ROSTER, **self._roster(
            [USER_JID, self.GUEST], added_by=USER_JID,
        ))
        await sidecar.say(proto.MSG_GROUP_ROSTER, **self._roster([self.GUEST]))

        message = await sidecar.expect(proto.MSG_LEAVE_GROUP)
        assert message["group_jid"] == self.GROUP

    async def test_a_member_writing_in_a_group_with_no_room_asks_for_its_roster(
        self, bridge, sidecar, config,
    ):
        """The sidecar sends a roster once, so a room deleted since stayed
        gone until somebody joined or left (#1403)."""
        bind_user(config)
        await sidecar.say(proto.MSG_INBOUND, **dict(
            message_id="M1", jid=self.GROUP, group=True, sender_jid=USER_JID,
            sender_lid="", mentions_bot=False, mentions=[], message_type="text",
            text="hello", username="A", timestamp=int(time.time()),
        ))
        message = await sidecar.expect(proto.MSG_FETCH_ROSTER)
        assert message["group_jid"] == self.GROUP

    async def test_how_often_a_group_is_asked_for(self, bridge, sidecar, config):
        """Each request is a read from WhatsApp, and a group whose roster
        makes no room would ask with every message."""
        clock = [1000.0]
        bridge._monotonic = lambda: clock[0]
        asked = []

        async def record(kind, jid):
            asked.append(jid)
            return len(asked) > 1

        bridge._write_group_frame = record
        bind_user(config)
        ids = iter(range(100))

        async def message(text="hello"):
            before = len(asked)
            await bridge._apply_with_retry(proto.inbound_event(dict(
                message_id=f"M{next(ids)}", jid=self.GROUP, group=True,
                sender_jid=USER_JID, sender_lid="", mentions_bot=False, mentions=[],
                message_type="text", text=text, username="A",
                reply_to_message_id=None, timestamp=int(time.time()),
            )))
            return len(asked) - before

        async def roster(members):
            await bridge._apply_with_retry(proto.group_roster(self._roster(members)))

        def delete_room():
            with db.get_db(config.db_path) as conn:
                token = db.resolve_room_token(conn, "whatsapp", self.GROUP)
                db._delete_room_rows(conn, token, keep_switch=db._keep_switch(conn, token))

        # The first request was not written, so it does not count.
        assert await message() == 1
        assert await message() == 1
        assert await message() == 0
        # Nothing came back: asked again soon.
        clock[0] += bridge_module.ROSTER_RETRY_SECONDS
        assert await message() == 1
        # A roster came and made no room: not for a while.
        await roster([self.GUEST])
        clock[0] += bridge_module.ROSTER_RETRY_SECONDS
        assert await message() == 0
        clock[0] += bridge_module.ROSTER_NO_ROOM_SECONDS
        assert await message() == 1
        # The room was made, so a delete starts over.
        await roster([USER_JID, self.GUEST])
        await message("!istota off")
        delete_room()
        assert await message() == 0
        # Switched on: asked at once, whatever was asked before.
        bridge._roster_wait[self.GROUP] = clock[0] + 600
        assert await message("!istota on") == 1
        assert await message("!istota on") == 0
        await roster([USER_JID, self.GUEST])
        delete_room()
        assert await message() == 1


class TestClaimingEarlierGroupMedia:
    """ISSUE-658 over the real socket: an addressed turn that quotes an
    unopened photo asks the sidecar for it, and the task gets the file."""

    GROUP = "120363000000000001@g.us"
    BOB = "15557654321@s.whatsapp.net"
    INBOX = "/Users/alice/inbox/whatsapp_0123456789abcdef.jpg"

    def _group(self, config):
        bind_user(config)
        config.users["bob"] = UserConfig()
        with db.get_db(config.db_path) as conn:
            db.set_whatsapp_binding(conn, "bob", bootstrap_phone_number="+15557654321")
            db.latch_whatsapp_jid(conn, "bob", jid=self.BOB)
        with db.get_db(config.db_path) as conn:
            webhook_module.handle_whatsapp_batch(conn, config, [proto.group_roster({
                "group_jid": self.GROUP, "subject": "Family", "added_by": USER_JID,
                "bot_present": True,
                "participants": [{"jid": USER_JID, "lid": ""}, {"jid": self.BOB, "lid": ""}],
            })], provider=BAILEYS)

    def _frame(self, message_id, message_type, text, **extra):
        return dict(
            message_id=message_id, jid=self.GROUP, group=True, sender_jid=USER_JID,
            sender_lid="", mentions_bot=False, mentions=[], username="Alice",
            message_type=message_type, text=text,
            timestamp=int(datetime.now(timezone.utc).timestamp()), **extra,
        )

    @staticmethod
    def _fake_staging(monkeypatch, staged):
        def stage(config, media_dir, event, classified=None):
            if event.media.error is not None:
                return event
            staged.append(event.media.staged_path)
            return dataclasses.replace(event, media=dataclasses.replace(
                event.media, staged_path=TestClaimingEarlierGroupMedia.INBOX,
                attached_for_user="alice",
            ))

        monkeypatch.setattr(bridge_module, "stage_inbound_media", stage)

    def _tasks(self, config):
        with db.get_db(config.db_path) as conn:
            return [db.get_task(conn, row[0]) for row in conn.execute(
                "SELECT id FROM tasks WHERE source_type = 'whatsapp' ORDER BY id",
            ).fetchall()]

    async def test_a_quoted_photo_is_fetched_and_attached(
        self, bridge, sidecar, config, monkeypatch,
    ):
        self._group(config)
        staged = []
        self._fake_staging(monkeypatch, staged)
        await sidecar.say(proto.MSG_INBOUND, **self._frame(
            "P1", "image", None, media_error="download_failed",
        ))
        await sidecar.say(proto.MSG_INBOUND, **self._frame(
            "T1", "text", "Istota what is this?", reply_to_message_id="P1",
        ))

        request = await sidecar.expect(proto.MSG_FETCH_MEDIA)
        assert (request["chat"], request["message_id"]) == (self.GROUP, "P1")
        await sidecar.say(
            proto.MSG_MEDIA_RESULT, request_id=request["request_id"], ok=True,
            message_type="image", media_name="0123456789abcdef0123456789abcdef.jpg",
            media_mime="image/jpeg", media_bytes=10, media_error=None,
        )

        tasks = await wait_for(lambda: self._tasks(config))
        assert tasks[0].attachments == [self.INBOX]
        assert staged == ["0123456789abcdef0123456789abcdef.jpg"]

    async def test_an_unaddressed_follow_up_asks_for_nothing(
        self, bridge, sidecar, config, monkeypatch,
    ):
        self._group(config)
        self._fake_staging(monkeypatch, [])
        await sidecar.say(proto.MSG_INBOUND, **self._frame(
            "P1", "image", None, media_error="download_failed",
        ))
        await sidecar.say(proto.MSG_INBOUND, **self._frame("T1", "text", "what is this?"))

        def recorded():
            with db.get_db(config.db_path) as conn:
                return conn.execute(
                    "SELECT 1 FROM processed_whatsapp WHERE message_id = 'T1'",
                ).fetchone()

        assert await wait_for(recorded)
        with pytest.raises(asyncio.TimeoutError):
            await sidecar.next_message(timeout=0.3)

    async def test_a_sidecar_with_nothing_held_leaves_the_turn_as_it_came(
        self, bridge, sidecar, config, monkeypatch,
    ):
        self._group(config)
        self._fake_staging(monkeypatch, [])
        await sidecar.say(proto.MSG_INBOUND, **self._frame(
            "P1", "image", None, media_error="download_failed",
        ))
        await sidecar.say(proto.MSG_INBOUND, **self._frame(
            "T1", "text", "Istota what is this?", reply_to_message_id="P1",
        ))
        request = await sidecar.expect(proto.MSG_FETCH_MEDIA)
        await sidecar.say(
            proto.MSG_MEDIA_RESULT, request_id=request["request_id"], ok=False,
        )

        tasks = await wait_for(lambda: self._tasks(config))
        assert not tasks[0].attachments

    async def test_a_sidecar_that_never_answers_is_nothing_to_claim(
        self, bridge, sidecar, monkeypatch,
    ):
        monkeypatch.setattr(bridge_module, "FETCH_MEDIA_TIMEOUT_SECONDS", 0.2)
        task = asyncio.ensure_future(bridge.fetch_media(self.GROUP, "P1"))
        await sidecar.expect(proto.MSG_FETCH_MEDIA)

        assert await asyncio.wait_for(task, timeout=2.0) is None
        assert not bridge._pending

    async def test_after_one_unanswered_fetch_the_link_asks_no_more(
        self, bridge, sidecar, sockets, monkeypatch,
    ):
        """A sidecar predating the frame costs one timeout per link, not one
        per claiming turn, and a fresh `hello` asks again."""
        monkeypatch.setattr(bridge_module, "FETCH_MEDIA_TIMEOUT_SECONDS", 0.2)
        first = asyncio.ensure_future(bridge.fetch_media(self.GROUP, "P1"))
        await sidecar.expect(proto.MSG_FETCH_MEDIA)
        assert await asyncio.wait_for(first, timeout=2.0) is None

        assert await asyncio.wait_for(
            bridge.fetch_media(self.GROUP, "P2"), timeout=0.1,
        ) is None
        with pytest.raises(asyncio.TimeoutError):
            await sidecar.next_message(timeout=0.2)

        await sidecar.close()
        async with connected(bridge, sockets) as again:
            task = asyncio.ensure_future(bridge.fetch_media(self.GROUP, "P3"))
            request = await again.expect(proto.MSG_FETCH_MEDIA)
            assert request["message_id"] == "P3"
            task.cancel()

    async def test_a_send_result_cannot_answer_a_fetch(
        self, bridge, sidecar, monkeypatch,
    ):
        monkeypatch.setattr(bridge_module, "FETCH_MEDIA_TIMEOUT_SECONDS", 0.3)
        task = asyncio.ensure_future(bridge.fetch_media(self.GROUP, "P1"))
        request = await sidecar.expect(proto.MSG_FETCH_MEDIA)
        await sidecar.say(
            proto.MSG_SEND_RESULT, request_id=request["request_id"], ok=True,
            message_id="X",
        )

        assert await asyncio.wait_for(task, timeout=2.0) is None
        assert bridge.status.malformed_lines >= 1


class TestTheReactFrame:
    """ISSUE-655: a group ack answered with a reaction over the real socket."""

    GROUP = "120363000000000001@g.us"

    async def test_the_frame_names_the_inbound_message_and_the_answer_counts(
        self, bridge, sidecar,
    ):
        task = asyncio.ensure_future(
            bridge.react(self.GROUP, "BAE5THANKS", "\N{THUMBS UP SIGN}"),
        )
        request = await sidecar.expect(proto.MSG_REACT)
        await sidecar.say(
            proto.MSG_SEND_RESULT, request_id=request["request_id"], ok=True,
            message_id="BAE5REACT",
        )

        assert await asyncio.wait_for(task, timeout=2.0) is True
        assert (request["to"], request["message_id"], request["reaction"]) == (
            self.GROUP, "BAE5THANKS", "\N{THUMBS UP SIGN}")

    async def test_a_refusal_is_a_failed_reaction(self, bridge, sidecar):
        task = asyncio.ensure_future(bridge.react(self.GROUP, "GONE", "x"))
        request = await sidecar.expect(proto.MSG_REACT)
        await sidecar.say(
            proto.MSG_SEND_RESULT, request_id=request["request_id"], ok=False,
            reason="rejected", definite=True,
        )
        assert await asyncio.wait_for(task, timeout=2.0) is False

    async def test_a_sidecar_that_never_answers_is_a_failed_reaction(
        self, bridge, sidecar, monkeypatch,
    ):
        """What a sidecar predating the frame does: log it and say nothing."""
        monkeypatch.setattr(bridge_module, "REACT_TIMEOUT_SECONDS", 0.2)
        task = asyncio.ensure_future(bridge.react(self.GROUP, "BAE5THANKS", "x"))
        await sidecar.expect(proto.MSG_REACT)
        assert await asyncio.wait_for(task, timeout=2.0) is False
        assert not bridge._pending

    def _held(self, config):
        """A held ack task, its turn and its decision, as `record_inbound`
        leaves them."""
        from istota.rooms import ack_reaction

        with db.get_db(config.db_path) as conn:
            db.register_room(conn, "grp", USER, origin="whatsapp", name="Family")
            message_id = db.add_message(
                conn, "grp", role="user", body="Thanks!", origin_surface="whatsapp",
                author_user_id=USER,
            )
            task_id = db.create_task(
                conn, prompt="Thanks!", user_id=USER, source_type="whatsapp",
                conversation_token="grp", scheduled_for=ack_reaction.hold_until(),
            )
            conn.execute(
                "UPDATE messages SET task_id = ? WHERE id = ?", (task_id, message_id),
            )
            conn.execute(
                "INSERT INTO speech_gate_decisions (room_token, surface, user_id, "
                "message_id, spoke, rung, kind) VALUES ('grp', 'whatsapp', ?, ?, 1, "
                "'classifier', 'ack')", (USER, message_id),
            )
        return task_id, message_id

    def _state(self, config, task_id, message_id):
        with db.get_db(config.db_path) as conn:
            task = conn.execute(
                "SELECT scheduled_for FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            reacted = conn.execute(
                "SELECT reacted FROM speech_gate_decisions WHERE message_id = ?",
                (message_id,),
            ).fetchone()[0]
        return task, reacted

    async def test_a_sent_reaction_removes_the_held_task(self, bridge, sidecar, config):
        task_id, message_id = self._held(config)
        result = webhook_module.WhatsAppEventResult(
            "group_ack", user_id=USER, task_id=task_id, react_jid=self.GROUP,
            react_message_id="BAE5THANKS", react_turn_id=message_id,
        )
        settle = asyncio.ensure_future(bridge._react_to_held_ack(result))
        request = await sidecar.expect(proto.MSG_REACT)
        await sidecar.say(
            proto.MSG_SEND_RESULT, request_id=request["request_id"], ok=True,
            message_id="BAE5REACT",
        )
        await asyncio.wait_for(settle, timeout=2.0)

        assert self._state(config, task_id, message_id) == (None, 1)

    async def test_the_ack_type_picks_the_emoji_in_the_react_frame(
        self, bridge, sidecar, config,
    ):
        """ISSUE-657: a `funny` ack sends an emoji from the `funny` list."""
        from istota.rooms import ack_reaction

        funny = ["\N{FACE WITH TEARS OF JOY}", "\N{OCTOPUS}"]
        config.speech_gate.ack_reactions = {"default": ["\N{PARTY POPPER}"], "funny": funny}
        task_id, message_id = self._held(config)
        result = webhook_module.WhatsAppEventResult(
            "group_ack", user_id=USER, task_id=task_id, react_jid=self.GROUP,
            react_message_id="BAE5HAHA", react_turn_id=message_id,
            react_ack_type="funny",
        )
        settle = asyncio.ensure_future(bridge._react_to_held_ack(result))
        request = await sidecar.expect(proto.MSG_REACT)
        await sidecar.say(
            proto.MSG_SEND_RESULT, request_id=request["request_id"], ok=True,
            message_id="BAE5REACT",
        )
        await asyncio.wait_for(settle, timeout=2.0)

        assert request["reaction"] in funny
        assert request["reaction"] == ack_reaction.pick(config, "funny", "BAE5HAHA")
        with db.get_db(config.db_path) as conn:
            recorded = conn.execute(
                "SELECT reaction FROM speech_gate_decisions WHERE message_id = ?",
                (message_id,),
            ).fetchone()[0]
        assert recorded == request["reaction"]

    async def test_no_answer_releases_the_held_task(
        self, bridge, sidecar, config, monkeypatch,
    ):
        monkeypatch.setattr(bridge_module, "REACT_TIMEOUT_SECONDS", 0.2)
        task_id, message_id = self._held(config)
        result = webhook_module.WhatsAppEventResult(
            "group_ack", user_id=USER, task_id=task_id, react_jid=self.GROUP,
            react_message_id="BAE5THANKS", react_turn_id=message_id,
        )
        settle = asyncio.ensure_future(bridge._react_to_held_ack(result))
        await sidecar.expect(proto.MSG_REACT)
        await asyncio.wait_for(settle, timeout=2.0)

        task, reacted = self._state(config, task_id, message_id)
        assert task is not None and task["scheduled_for"] is None
        assert reacted == 0
