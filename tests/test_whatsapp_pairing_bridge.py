"""`repair_session`: re-pairing from a running bridge, against a fake sidecar.

Every property here is about **evidence**. There is no advisory lock on the
session directory, so nothing can ask whether a Baileys client still holds it;
the sequence causes the answer instead, by asking a connected sidecar to stop
and moving the directory only after the link drop its own frame produced. So
the assertions are orderings over what crossed the socket, not outcomes:

**A drop the frame did not cause is not evidence**, and the case that says so
drives a sidecar that leaves without being asked. `index.js` starts the Baileys
session without waiting for the daemon link and retries the link on its own
timer, so a live sidecar holds the directory for a window at every boot while
`connected` reads false — renaming there leaves the survivor writing the old
dead credential into the freshly created directory, which is a window that
waits out its TTL for a code that cannot come.

**An abort leaves the original directory holding its original file.** Asserting
that the call returned false would pass against an implementation that moved
the credential and then reported a failure, which is the one outcome an
operator cannot undo from a status line.

**One rename implementation, reached by both entry points.** A second copy of a
credential-moving path passes its own tests and drifts the first time either is
fixed, so the sharing is asserted by behaviour rather than read.

**A send inside an open window settles `failed` in `sent_whatsapp`.** The
sequence clears the permanent-fatal latch — `resume()`'s fresh supervisor reads
it at its first statement, so it has to — and `logical_key` is UNIQUE with
nothing deleting from that table, so an `unknown` row there is a task result, a
confirmation prompt or an admin alert that can never be sent. The assertion is
on the row, not on the refusal.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sqlite3
import time
from pathlib import Path

import pytest

from istota import db
from istota.config import Config, UserConfig
from istota.transport.whatsapp import baileys_protocol as proto, outbound
from istota.transport.whatsapp import baileys_bridge as bridge_module
from istota.transport.whatsapp import pairing_relay
from istota.transport.whatsapp.baileys_bridge import (
    PAIRING_ALREADY,
    PAIRING_COOLDOWN,
    PAIRING_FAILED,
    PAIRING_FRAME_UNSENT,
    PAIRING_NO_WINDOW,
    PAIRING_OK,
    PAIRING_RESET_REFUSED,
    PAIRING_SESSION_DIR_UNUSABLE,
    PAIRING_SESSION_LIVE,
    PAIRING_SHAPE_UNSUPPORTED,
    PAIRING_SIDECAR_ABSENT,
    PAIRING_SIDECAR_RETURNED,
    PAIRING_STOPPING,
    PAIRING_STOP_TIMEOUT,
    BaileysBridge,
    dir_holds_a_session,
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

#: The argv the spawned shape is given: a child that stays alive until it is
#: reaped, so the supervisor's own state is what the tests drive rather than a
#: crash loop.
IDLE_CHILD = ("/bin/sh", "-c", "sleep 30")

#: What lives in the session directory, so an abort can be asserted to have
#: left it there and a move can be asserted to have carried it.
CREDS = '{"me":"the paired device"}'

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


def make_bridge(config, sockets, **kwargs) -> BaileysBridge:
    """A bridge with every pairing bound short enough to be reachable.

    The two waits are 60s and 15s in production, so a test that took them as
    written would either hang or assert nothing. The relay path is explicit
    rather than derived, because `default_pairing_relay_path` reads the
    config's workspace and this file is about the sequence, not about where the
    file lands.
    """
    kwargs.setdefault("send_timeout", 2.0)
    kwargs.setdefault("sidecar_return_timeout", 0.3)
    kwargs.setdefault("sidecar_stop_timeout", 0.3)
    kwargs.setdefault("pairing_window_seconds", 30.0)
    kwargs.setdefault("pairing_relay_path", sockets.path / "whatsapp-pairing.json")
    return BaileysBridge(
        config, socket_path=sockets.socket, session_dir=sockets.session, **kwargs,
    )


@contextlib.asynccontextmanager
async def running(config, sockets, *, paired: bool = True, **kwargs):
    """A started bridge, over a session directory that holds a credential.

    **The credential is written before `start()`, not after, and that ordering
    is the fixture's subject rather than its plumbing.** A paired deployment
    has `creds.json` on disk before the daemon comes up — nothing writes one
    into a running bridge's directory but the sidecar — and `start()` reads the
    directory to decide whether this bridge is attached to a session that can
    send at all. Seeding afterwards models a host that was unpaired at boot and
    then acquired a credential with no `ready` behind it, which is a state no
    deployment reaches; it also made every send case here a fake more capable
    than the thing it stood in for, which is `.claude/rules/testbed.md`'s
    recurring entry.

    `paired=False` is the other real shape: a host that has never paired, or
    one whose window expired unscanned before a restart. Both leave a directory
    with no auth state in it, and the bridge is expected to refuse sends
    definitely rather than write them at a sidecar that cannot carry them.

    0600 explicitly, because that is the mode the sidecar's own umask leaves —
    so `harden_session_files` finds nothing to narrow and the fixture is not
    exercising the repair path incidentally on its way to a send assertion.
    """
    instance = make_bridge(config, sockets, **kwargs)
    if paired:
        sockets.session.mkdir(parents=True, exist_ok=True)
        creds = sockets.session / "creds.json"
        creds.write_text(CREDS)
        creds.chmod(0o600)
    await instance.start()
    try:
        yield instance
    finally:
        await instance.stop()


class Sidecar:
    """One fake sidecar plus a background reader, so frames are timestamped.

    `FakeSidecar.received` only fills when a test reads a frame by hand, which
    is no use for an ordering assertion about a frame nobody was waiting for.
    This reads continuously and stamps each one against the loop clock.

    `closes_on_shutdown` is the shipped sidecar's own behaviour —
    `session.stop().finally(() => process.exit(0))`, with no cancel — and it is
    a switch because a sidecar that ignores the frame is one of the cases.
    """

    def __init__(self, fake: FakeSidecar, *, closes_on_shutdown: bool) -> None:
        self._fake = fake
        self._closes = closes_on_shutdown
        self.frames: list[tuple[float, dict]] = []
        self.closed_at: float | None = None
        self._reader: asyncio.Task | None = None

    async def _read(self) -> None:
        while True:
            try:
                payload = await self._fake.next_message(timeout=60.0)
            except (asyncio.CancelledError, GeneratorExit):
                raise
            except Exception:
                return
            self.frames.append((asyncio.get_running_loop().time(), payload))
            if self._closes and payload.get("type") == proto.MSG_SHUTDOWN:
                self.closed_at = asyncio.get_running_loop().time()
                await self._fake.drop()
                return

    def start(self) -> None:
        self._reader = asyncio.ensure_future(self._read())

    async def stop(self) -> None:
        if self._reader is not None:
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader
            self._reader = None

    @property
    def types(self) -> list[str]:
        return [payload["type"] for _, payload in self.frames]

    @property
    def shutdowns(self) -> int:
        return self.types.count(proto.MSG_SHUTDOWN)

    def first_at(self, message_type: str) -> float | None:
        for at, payload in self.frames:
            if payload["type"] == message_type:
                return at
        return None

    async def drop(self) -> None:
        await self._fake.drop()

    async def say(self, message_type: str, /, **fields) -> None:
        await self._fake.say(message_type, **fields)


@contextlib.asynccontextmanager
async def sidecar(instance, sockets, *, closes_on_shutdown: bool = True):
    """A sidecar the bridge has actually adopted.

    `open_unix_connection` returns when the kernel completes the connect, which
    is before `_on_connect` has negotiated and taken the writer — so a test
    that calls `repair_session` immediately is racing the bridge's own
    `_writer` assignment and would see the sequence wait rather than send.
    """
    fake = FakeSidecar(sockets.socket)
    await fake.connect()
    await wait_for(lambda: instance.status.connected is True)
    peer = Sidecar(fake, closes_on_shutdown=closes_on_shutdown)
    peer.start()
    try:
        yield peer
    finally:
        await peer.stop()
        await fake.close()


async def latch_fatal(instance, peer) -> None:
    """Put the bridge in the state a logged-out session leaves it in."""
    await peer.say(proto.MSG_FATAL, reason="logged_out")
    await wait_for(lambda: instance.status.fatal_is_permanent is True)


def archives(sockets) -> list[Path]:
    """Every `.old-<stamp>` sibling of the session directory."""
    return sorted(
        path
        for path in sockets.session.parent.iterdir()
        if path.is_dir() and path.name.startswith(sockets.session.name + ".")
    )


def record_renames(monkeypatch) -> list[float]:
    """When `os.rename` ran, on the loop clock.

    The same instrument `TestTheSessionReset` uses to put its single-writer
    probe on the rename itself: asserting after the call returns would pass
    against an implementation that moved first and settled second.
    """
    stamps: list[float] = []
    real = os.rename

    def recording(src, dst, *args, **kwargs):
        stamps.append(asyncio.get_running_loop().time())
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "rename", recording)
    return stamps


def bind_user(config: Config) -> None:
    with db.get_db(config.db_path) as conn:
        db.set_whatsapp_binding(
            conn, USER, bootstrap_phone_number=USER_NUMBER,
        )
        db.latch_whatsapp_jid(conn, USER, jid=USER_JID)


def use_bridge_as_adapter(monkeypatch, instance) -> None:
    adapter = WhatsAppProviderAdapter(
        name="baileys", caps=BAILEYS_CAPS, parse_webhook=None,
        send=instance.send, verify_signature=None,
    )
    monkeypatch.setattr(outbound, "active_adapter", lambda config: adapter)


def ledger_row(config: Config, logical_key: str) -> sqlite3.Row:
    with db.get_db(config.db_path) as conn:
        return conn.execute(
            "SELECT * FROM sent_whatsapp WHERE logical_key = ?", (logical_key,),
        ).fetchone()


# ---------------------------------------------------------------------------
# The evidence
# ---------------------------------------------------------------------------


class TestTheFrameIsTheEvidence:
    """The rename follows a drop the daemon caused, and nothing else."""

    async def test_the_archive_appears_only_after_the_frame_and_the_drop(
        self, config, sockets, monkeypatch,
    ):
        """The ordering the whole design turns on, asserted over the socket.

        Three stamps, and each has to be behind the next: the `shutdown` frame
        reaching the sidecar, the close that frame caused, and the rename. An
        assertion that merely required the archive to exist would pass against
        a sequence that renamed first and asked afterwards.
        """
        renames = record_renames(monkeypatch)
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)
                result = await instance.repair_session(USER)

            assert result.ok is True, result.message
            assert result.reason == PAIRING_OK
            assert result.restart_spent is True

            frame_at = peer.first_at(proto.MSG_SHUTDOWN)
            assert frame_at is not None, peer.types
            assert peer.closed_at is not None
            assert peer.closed_at >= frame_at
            assert renames, "the session directory was never moved"
            assert renames[0] >= peer.closed_at

            moved = result.moved_to
            assert moved is not None
            assert (moved / "creds.json").read_text() == CREDS
            assert sockets.session.is_dir()
            assert list(sockets.session.iterdir()) == []
            assert mode_of(sockets.session) == 0o700

    async def test_a_drop_the_frame_did_not_cause_is_not_evidence(
        self, config, sockets, monkeypatch,
    ):
        """The negative control, and it is the whole design.

        One sidecar connects and leaves without being asked; a second connects
        and ignores `shutdown`. Nothing may move: the first drop says nothing
        about who holds the directory now, and the second sidecar is still
        holding it.

        **The control is removing *both* `_link_dropped.clear()` calls** — the
        one in `_on_connect` and the one in `_repair_by_frame` — which turns
        the latch into "has any disconnect ever happened", i.e. the passive
        draft. Removing either alone turns nothing red, measured: each carries
        the property on its own, so the pair is defence in depth and a control
        naming one of them would be a control that could not fail.

        With both gone this case goes red on the reason, because the
        returned-sidecar check after the wait still refuses. Removing that as
        well is what turns the archive and marker assertions red, which is the
        corruption itself: `ok=True` with the credential moved out from under a
        sidecar that is connected at that moment.

        It also asserts the frame reached the *second* sidecar, so the
        neighbouring mutation of skipping the frame turns it red for its own
        reason rather than passing on this one's assertion.
        """
        renames = record_renames(monkeypatch)
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as first:
                await latch_fatal(instance, first)
                await first.drop()
            await wait_for(lambda: instance.status.connected is False)

            async with sidecar(
                instance, sockets, closes_on_shutdown=False,
            ) as second:
                result = await instance.repair_session(USER)

                assert result.ok is False
                assert result.reason == PAIRING_STOP_TIMEOUT
                assert second.shutdowns == 1, second.types

            assert renames == []
            assert archives(sockets) == []
            assert (sockets.session / "creds.json").read_text() == CREDS

    async def test_a_sidecar_that_ignores_the_frame_keeps_its_directory(
        self, config, sockets, monkeypatch,
    ):
        """Past the bound the directory is left alone, and the message says
        the restart is spent anyway.

        A sidecar slow past `sidecar_stop_timeout` still exits, so there is no
        version of this abort that costs nothing — which is why the
        confirmation copy promises the restart up front. The assertion is that
        the original directory still holds its original file, not that the
        call returned false: an implementation that moved the credential and
        then reported a failure satisfies the second and is the one outcome an
        operator cannot undo.
        """
        renames = record_renames(monkeypatch)
        async with running(config, sockets) as instance:
            async with sidecar(
                instance, sockets, closes_on_shutdown=False,
            ) as peer:
                await latch_fatal(instance, peer)
                result = await instance.repair_session(USER)

                assert result.reason == PAIRING_STOP_TIMEOUT
                assert result.restart_spent is True
                assert result.moved_to is None
                assert "restart is spent" in result.message
                # **The cooldown is stamped at the write, not at success**, so
                # it is already running: this abort cost a reconnect just as
                # surely as a re-pair that finished, and the churn is what the
                # cooldown rations. Stamping on success instead turns this
                # assertion red, and no other case reaches it.
                again = await instance.repair_session(USER)
                assert again.reason == PAIRING_COOLDOWN
                assert peer.shutdowns == 1, peer.types

            assert renames == []
            assert (sockets.session / "creds.json").read_text() == CREDS
            assert instance.pairing_window is None

    async def test_the_frame_goes_to_a_sidecar_that_arrives_late(
        self, config, sockets,
    ):
        """Waiting is for a peer to cause the drop *on*, never for a gap.

        Skipping the frame because nothing was connected is the passive path
        by another name, so the arriving sidecar has to receive it.
        """
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as first:
                await latch_fatal(instance, first)
                await first.drop()
            await wait_for(lambda: instance.status.connected is False)

            pending = asyncio.ensure_future(
                instance.repair_session(USER, force=True),
            )
            await asyncio.sleep(0.05)
            async with sidecar(instance, sockets) as second:
                result = await asyncio.wait_for(pending, timeout=5.0)

            assert result.ok is True, result.message
            assert second.shutdowns == 1, second.types
            assert result.moved_to is not None

    async def test_nothing_connecting_costs_nothing(self, config, sockets):
        """The one abort in the flow that really is a clean no-op.

        This is ISSUE-497's residual reached before anything is spent: a
        failing `npm ci` in the update cron stops the unit and aborts before
        either restart arm, so the sidecar can be left down with the reason
        only in the update log. No frame is written, nothing moves, and the
        result says the restart was not spent.
        """
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)
                await peer.drop()
                await wait_for(lambda: instance.status.connected is False)
                before = peer.shutdowns

                result = await instance.repair_session(USER)

                assert peer.shutdowns == before
            assert result.reason == PAIRING_SIDECAR_ABSENT
            assert result.restart_spent is False
            assert result.moved_to is None
            assert archives(sockets) == []
            assert (sockets.session / "creds.json").read_text() == CREDS
            assert instance.pairing_window is None


# ---------------------------------------------------------------------------
# The refusals in front of the frame
# ---------------------------------------------------------------------------


class TestTheRefusalsBeforeAnythingIsSpent:
    """Nothing that can refuse on what it already knows runs after the write."""

    async def test_a_working_session_is_refused_without_force(
        self, config, sockets,
    ):
        """`force` is a confirmation, not a mechanism switch — so the default
        cannot disconnect a link that may be working or about to come back."""
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as peer:
                result = await instance.repair_session(USER)

                assert result.ok is False
                assert result.reason == PAIRING_SESSION_LIVE
                assert peer.shutdowns == 0, peer.types
            assert (sockets.session / "creds.json").read_text() == CREDS

    async def test_a_working_session_proceeds_with_force(self, config, sockets):
        """The other half. One mechanism, two confirmations: the same frame is
        sent, and what differs is whether the caller was asked."""
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as peer:
                result = await instance.repair_session(USER, force=True)

                assert result.ok is True, result.message
                assert peer.shutdowns == 1, peer.types
            assert result.moved_to is not None

    async def test_an_unusable_session_directory_aborts_before_the_frame(
        self, config, sockets, monkeypatch,
    ):
        """Validate first. `ensure_session_dir` refuses a directory owned by
        another uid and a non-directory at the name, and hearing that after
        the sidecar is down is a restart spent on a sequence that was never
        going to finish."""
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)
                monkeypatch.setattr(
                    bridge_module,
                    "ensure_session_dir",
                    lambda path: (_ for _ in ()).throw(
                        PermissionError("owned by another uid"),
                    ),
                )
                result = await instance.repair_session(USER)

                assert result.reason == PAIRING_SESSION_DIR_UNUSABLE
                assert result.restart_spent is False
                assert peer.shutdowns == 0, peer.types
            assert (sockets.session / "creds.json").read_text() == CREDS

    async def test_a_second_concurrent_request_is_refused(
        self, config, sockets,
    ):
        """Single-flight, and it is not the same question as "a window is
        open": the window opens at the last step, so between the first call's
        arrival and that point the whole destructive half would otherwise be
        re-entrant."""
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)
                await peer.drop()
                await wait_for(lambda: instance.status.connected is False)
                before = peer.shutdowns

                first = asyncio.ensure_future(instance.repair_session(USER))
                await asyncio.sleep(0.02)
                second = await instance.repair_session("bob")

                assert second.ok is False
                assert second.reason == PAIRING_ALREADY
                assert peer.shutdowns == before

                outcome = await asyncio.wait_for(first, timeout=5.0)
                assert outcome.reason == PAIRING_SIDECAR_ABSENT

    async def test_an_open_window_refuses_a_second_repair(
        self, config, sockets,
    ):
        """The other single-flight guard, which is the one the route's 409
        reads. Asserted apart from the in-flight flag because they cover
        different halves of the sequence."""
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)
                first = await instance.repair_session(USER)
                assert first.ok is True, first.message

            second = await instance.repair_session("bob")
            assert second.reason == PAIRING_ALREADY
            assert second.window_id == first.window_id

    async def test_a_second_repair_inside_the_cooldown_is_refused(
        self, config, sockets,
    ):
        """`RESET_COOLDOWN` stands in for `reset_session`'s once-per-bridge
        flag, which is right for a one-shot CLI process and far too tight for
        a bridge that lives as long as the daemon.

        **The window is cancelled first, and without that this case asserts
        nothing**: with window #1 still open the `already_pairing` guard
        answers, so removing the cooldown — the named negative control — would
        leave it green. It asserts the reason string for the same reason the
        seven `SessionResetRefused` sites are asserted with `match=`.
        """
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)
                assert (await instance.repair_session(USER)).ok is True
            assert await instance.cancel_pairing() is True

            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)
                result = await instance.repair_session(USER)

                assert result.ok is False
                assert result.reason == PAIRING_COOLDOWN
                assert peer.shutdowns == 0, peer.types

    async def test_without_the_cooldown_a_second_repair_goes_through(
        self, config, sockets,
    ):
        """The control for the case above, run in the product rather than as a
        mutation: with the cooldown at zero the second re-pair is served, which
        is the loop `reset_session`'s flag exists to prevent and this
        deployment's bridge cannot use that flag for."""
        async with running(config, sockets, reset_cooldown=0.0) as instance:
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)
                assert (await instance.repair_session(USER)).ok is True
            assert await instance.cancel_pairing() is True

            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)
                result = await instance.repair_session(USER)

                assert result.ok is True, result.message
                assert peer.shutdowns == 1, peer.types


# ---------------------------------------------------------------------------
# The two shapes
# ---------------------------------------------------------------------------


class TestTheTwoShapes:
    """Which evidence is available decides which path runs."""

    async def test_the_spawned_shape_delegates_rather_than_sending_the_frame(
        self, config, sockets, monkeypatch,
    ):
        """`_supervise` returns its respawn delay to `RESPAWN_BASE_SECONDS`
        for any child that ran a while, so the sidecar this sequence asks to
        exit is back about a second later — into the directory the rename is
        about to move. `reset_session` settles with the supervisor instead, by
        awaiting the task and refusing if it outlived the wait.

        **The frame count is snapshotted after the fatal**, because
        `_supervise`'s own permanent-fatal arm sends a `shutdown` before
        `repair_session` is ever called: asserting zero would fail on a frame
        this sequence did not send.
        """
        monkeypatch.setattr(bridge_module, "RESPAWN_BASE_SECONDS", 0.001)
        entered: list[str] = []
        async with running(
            config, sockets, sidecar_argv=IDLE_CHILD,
        ) as instance:
            real_reset = instance.reset_session

            async def watched():
                entered.append("reset_session")
                return await real_reset()

            monkeypatch.setattr(instance, "reset_session", watched)

            async with sidecar(
                instance, sockets, closes_on_shutdown=False,
            ) as peer:
                await latch_fatal(instance, peer)
                await wait_for(
                    lambda: instance._supervisor.done() is True, timeout=15.0,
                )
                before = peer.shutdowns

                result = await instance.repair_session(USER)

                assert result.ok is True, result.message
                assert entered == ["reset_session"]
                assert peer.shutdowns == before, peer.types
            assert result.moved_to is not None
            assert (result.moved_to / "creds.json").read_text() == CREDS

    async def test_the_spawned_shape_refuses_a_forced_repair(
        self, config, sockets,
    ):
        """The cost of delegating, said out loud rather than left as a silent
        refusal: `reset_session` requires a permanent fault, so a forced
        re-pair of a working session is not available on the shape the
        developer checkout runs, which `istota whatsapp pair` already owns."""
        async with running(
            config, sockets, sidecar_argv=IDLE_CHILD,
        ) as instance:
            async with sidecar(instance, sockets) as peer:
                result = await instance.repair_session(USER, force=True)

                assert result.ok is False
                assert result.reason == PAIRING_SHAPE_UNSUPPORTED
                assert "istota whatsapp pair --reset" in result.message
                assert peer.shutdowns == 0, peer.types

    async def test_the_spawned_shape_runs_a_sidecar_again(
        self, config, sockets, monkeypatch,
    ):
        """**A spawn, not a flag.** Both permanent-fatal arms in `_supervise`
        `return`, and clearing the latch does not resurrect a coroutine that
        has already ended — so a case asserting `fatal_is_permanent is False`
        passes while the deployment stays dead for ever. This is the resume
        `_supervise`'s docstring recorded as owed.
        """
        monkeypatch.setattr(bridge_module, "RESPAWN_BASE_SECONDS", 0.001)
        async with running(
            config, sockets, sidecar_argv=IDLE_CHILD,
        ) as instance:
            await wait_for(lambda: instance._process is not None, timeout=5.0)
            first_child = instance._process
            assert first_child is not None

            async with sidecar(
                instance, sockets, closes_on_shutdown=False,
            ) as peer:
                await latch_fatal(instance, peer)
                await wait_for(
                    lambda: instance._supervisor.done() is True, timeout=15.0,
                )
                assert instance._process is None

                result = await instance.repair_session(USER)

            assert result.ok is True, result.message
            await wait_for(lambda: instance._process is not None, timeout=5.0)
            assert instance._process is not first_child
            assert instance._process.returncode is None
            assert instance.status.fatal_is_permanent is False

    async def test_the_external_unit_shape_spawns_nothing(
        self, config, sockets,
    ):
        """On `sidecar_argv=()` there is no supervisor to resume and the unit's
        own `Restart=always` has already scheduled the start. The latch is
        cleared, which is what `_handle_qr`'s window branch and the resumed
        sidecar both need, and no child is created."""
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)
                result = await instance.repair_session(USER)

            assert result.ok is True, result.message
            assert instance.resume() is False
            assert instance._supervisor is None
            assert instance._process is None
            assert instance.status.fatal_is_permanent is False
            assert instance.status.fatal_reason is None


# ---------------------------------------------------------------------------
# One rename implementation
# ---------------------------------------------------------------------------


class TestOneRenameImplementation:
    """A second copy of a credential-moving path is the expensive kind of
    duplication: cheap to write, passing its own tests, and drifting the first
    time either one is fixed. Asserted by behaviour, because reading the two
    is exactly what would not notice."""

    async def test_repair_session_reaches_the_shared_core(
        self, config, sockets, monkeypatch,
    ):
        async with running(config, sockets) as instance:
            reached = wrap_move_aside(monkeypatch, instance)
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)
                result = await instance.repair_session(USER)

            assert result.ok is True, result.message
            assert reached == [True]

    async def test_reset_session_reaches_the_shared_core(
        self, config, sockets, monkeypatch,
    ):
        monkeypatch.setattr(bridge_module, "RESPAWN_BASE_SECONDS", 0.001)
        async with running(
            config, sockets, sidecar_argv=IDLE_CHILD,
        ) as instance:
            reached = wrap_move_aside(monkeypatch, instance)
            async with sidecar(
                instance, sockets, closes_on_shutdown=False,
            ) as peer:
                await latch_fatal(instance, peer)
                moved = await instance.reset_session()

            assert moved is not None
            assert reached == [True]

    async def test_an_already_empty_directory_is_not_archived_again(
        self, config, sockets,
    ):
        """The routine case, not an edge one: the reference deployment
        restarts its units on every commit, so a 300s window meets one fairly
        often and the recovery is another window against the directory that
        move already emptied. Archiving nothing a second time would accumulate
        directories nothing sweeps while telling the operator two of them
        matter."""
        async with running(config, sockets) as instance:
            (sockets.session / "creds.json").unlink()
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)
                result = await instance.repair_session(USER)

            assert result.ok is True, result.message
            assert result.moved_to is None
            assert archives(sockets) == []
            assert instance.status.fatal_is_permanent is False
            assert instance.pairing_window is not None
            assert instance.pairing_window.destructive is False


class TestTheBranchesNothingReachedBefore:
    """Six `PairingResult` branches both reviewers found untested, including
    the never-raises contract itself. Each is a state an operator is told
    about, so each has to have been produced at least once."""

    async def test_a_sidecar_reconnecting_before_the_move_is_refused(
        self, config, sockets, monkeypatch,
    ):
        """`PAIRING_SIDECAR_RETURNED` is the last line of defence — with both
        latch clears removed it is what still refuses — and it was reachable
        only as the third step of a combined mutation.

        Driven directly: the frame is answered as written while the peer stays
        connected, and the drop latch is raised by hand. That is the shape a
        respawn beating the rename produces, and the only thing between it and
        a credential moved out from under a live writer is this check.
        """
        renames = record_renames(monkeypatch)
        async with running(config, sockets) as instance:
            async with sidecar(
                instance, sockets, closes_on_shutdown=False,
            ) as peer:
                await latch_fatal(instance, peer)

                async def answered_but_still_connected(writer):
                    instance._link_dropped.set()
                    return True

                monkeypatch.setattr(
                    instance, "_write_shutdown_frame",
                    answered_but_still_connected,
                )
                result = await instance.repair_session(USER)

                assert result.reason == PAIRING_SIDECAR_RETURNED
                assert result.restart_spent is True
                assert peer.shutdowns == 0, peer.types

            assert renames == []
            assert archives(sockets) == []
            assert (sockets.session / "creds.json").read_text() == CREDS

    async def test_a_frame_that_cannot_be_written_costs_nothing(
        self, config, sockets, monkeypatch,
    ):
        """`PAIRING_FRAME_UNSENT`, the other clean no-op: nothing left this
        process, so no restart was spent and no cooldown is stamped — which is
        what lets the operator retry at once."""
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)

                async def refuse(writer):
                    return False

                monkeypatch.setattr(instance, "_write_shutdown_frame", refuse)
                result = await instance.repair_session(USER)

                assert result.reason == PAIRING_FRAME_UNSENT
                assert result.restart_spent is False
                assert result.moved_to is None
            assert instance._cooldown_remaining() == 0
            assert (sockets.session / "creds.json").read_text() == CREDS

    async def test_a_stopping_bridge_refuses(self, config, sockets):
        """`PAIRING_STOPPING`. `stop()` cancels the supervisor and reaps
        concurrently, so a repair racing it would contend for the same child
        and the same directory."""
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)
                instance._stopping = True
                try:
                    result = await instance.repair_session(USER)
                finally:
                    instance._stopping = False

                assert result.reason == PAIRING_STOPPING
                assert result.restart_spent is False
                assert peer.shutdowns == 0, peer.types

    async def test_the_never_raises_contract_holds(
        self, config, sockets, monkeypatch,
    ):
        """`PAIRING_FAILED`, and the contract the docstring states: this runs
        from a scheduler tick and from a web route, neither of which can act
        on an exception. The in-flight flag has to come back too, or one raise
        wedges the surface for the life of the process."""
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)

                def explode():
                    raise RuntimeError("the disk went away")

                monkeypatch.setattr(instance, "_move_session_aside", explode)
                result = await instance.repair_session(USER)

                assert result.ok is False
                assert result.reason == PAIRING_FAILED
                assert instance._repairing is False
                assert peer.shutdowns == 1, peer.types

    async def test_the_spawned_shape_reports_its_once_per_bridge_bound(
        self, config, sockets, monkeypatch,
    ):
        """`PAIRING_RESET_REFUSED`, ahead of the cooldown rather than behind
        it. Behind it the operator is told to wait a few minutes and then, a
        few minutes later, refused for good — two messages pointing in
        different directions, neither naming the state they are in."""
        monkeypatch.setattr(bridge_module, "RESPAWN_BASE_SECONDS", 0.001)
        async with running(
            config, sockets, sidecar_argv=IDLE_CHILD, reset_cooldown=0.0,
        ) as instance:
            async with sidecar(
                instance, sockets, closes_on_shutdown=False,
            ) as peer:
                await latch_fatal(instance, peer)
                await wait_for(
                    lambda: instance._supervisor.done() is True, timeout=15.0,
                )
                assert (await instance.repair_session(USER)).ok is True
            assert await instance.cancel_pairing() is True

            result = await instance.repair_session(USER)
            assert result.reason == PAIRING_RESET_REFUSED
            # `pair --reset` would attach to this same bridge (#1383).
            assert "Restart this process" in result.message
            assert "istota whatsapp pair" not in result.message

    async def test_a_failed_delegated_reset_spends_no_restart(
        self, config, sockets, monkeypatch,
    ):
        """The delegated path's failure arm, and the decision behind it.

        Both reviewers flagged that this arm marked `restart_spent=True` and
        stamped no cooldown, which disagreed with two docstrings written in the
        same change. Reading the code settles it toward no restart: the
        supervisor's own permanent-fatal arm asks the child to stop and reaps
        it *before* `repair_session` is called, so nothing is spent until
        `resume()` spawns a fresh one — which only a returning reset reaches.
        Stamping a cooldown here would block a legitimate retry for ten
        minutes over a restart that never happened.

        So the assertion is that the cooldown is *not* running and the result
        does not claim a restart. Marking it spent turns the first two
        assertions red; stamping the cooldown turns the third.
        """
        monkeypatch.setattr(bridge_module, "RESPAWN_BASE_SECONDS", 0.001)
        async with running(
            config, sockets, sidecar_argv=IDLE_CHILD,
        ) as instance:
            async with sidecar(
                instance, sockets, closes_on_shutdown=False,
            ) as peer:
                await latch_fatal(instance, peer)
                await wait_for(
                    lambda: instance._supervisor.done() is True, timeout=15.0,
                )

                def explode():
                    raise OSError("the volume went read-only")

                monkeypatch.setattr(instance, "_move_session_aside", explode)
                result = await instance.repair_session(USER)

            assert result.ok is False
            assert result.reason == PAIRING_FAILED
            assert result.restart_spent is False
            assert instance._cooldown_remaining() == 0
            assert (sockets.session / "creds.json").read_text() == CREDS

    async def test_a_directory_holding_only_sidecar_files_is_not_archived(
        self, config, sockets,
    ):
        """The empty arm as production actually reaches it.

        The sidecar writes `sidecar.log` on every boot — before the daemon link
        is even up — and `logout-backoff.json` beside it, both inside the
        session directory. So an emptiness test answers True for a directory
        holding nothing but logs, and the arm is unreachable in exactly the
        case it exists for: a window a process restart orphaned, whose
        credential is already at a `.old-` sibling. The case that stood here
        arranged a bare directory, which a running sidecar never leaves.
        """
        async with running(config, sockets) as instance:
            (sockets.session / "creds.json").unlink()
            (sockets.session / "sidecar.log").write_text("info connecting\n")
            (sockets.session / "logout-backoff.json").write_text('{"count":2}')
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)
                result = await instance.repair_session(USER)

            assert result.ok is True, result.message
            assert result.moved_to is None
            assert archives(sockets) == []
            assert instance.pairing_window.destructive is False
            assert (sockets.session / "sidecar.log").exists()

    async def test_a_directory_holding_a_signal_key_is_archived(
        self, config, sockets,
    ):
        """The other side of that predicate, and why it is an allowlist of
        files to *ignore* rather than a list to count.
        `useMultiFileAuthState` writes a `.json` per Signal key under names
        this module has no business enumerating, so anything unrecognised is
        auth state."""
        async with running(config, sockets) as instance:
            (sockets.session / "creds.json").unlink()
            (sockets.session / "sidecar.log").write_text("info connecting\n")
            (sockets.session / "pre-key-7.json").write_text('{"private":"k"}')
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)
                result = await instance.repair_session(USER)

            assert result.ok is True, result.message
            assert result.moved_to is not None
            assert (result.moved_to / "pre-key-7.json").exists()


def wrap_move_aside(monkeypatch, instance) -> list[bool]:
    """Record that the shared core ran, and let it run."""
    reached: list[bool] = []
    real = instance._move_session_aside

    def watched():
        reached.append(True)
        return real()

    monkeypatch.setattr(instance, "_move_session_aside", watched)
    return reached


# ---------------------------------------------------------------------------
# The ledger inside a window
# ---------------------------------------------------------------------------


class TestASendInsideAWindow:
    """The consequence of clearing the latch, paid for in the same stage.

    `_send`'s only session gate was `fatal_is_permanent`. Clear it and nothing
    re-arms until a human scans, so for the whole window the bridge is
    attached to a sidecar restarting into an unpaired session: `writer.write`
    succeeds, the mark is set, and the answer either never comes or comes back
    as a link failure — both of which settle **`unknown`**, the one state
    `.claude/rules/whatsapp.md` says an operator can never resolve.
    `logical_key` is UNIQUE and nothing deletes from `sent_whatsapp`, so a
    task result, a confirmation prompt or an admin alert caught inside a
    window would be unsendable for good.

    Every case asserts the **row**. The refusal is not the thing that cannot
    be repaired afterwards.
    """

    async def test_a_send_inside_an_open_window_settles_failed(
        self, config, sockets, monkeypatch,
    ):
        """The arm on its own, with the state it has to discriminate against
        arranged deliberately: no latched fault, a connected sidecar, and no
        `send_result` ever answered. **Remove the `_send` window arm and this
        row settles `unknown`** at `send_timeout`, which is where the control
        has to go red.
        """
        bind_user(config)
        async with running(config, sockets) as instance:
            use_bridge_as_adapter(monkeypatch, instance)
            async with sidecar(instance, sockets) as peer:
                window = await instance.open_pairing_window(USER)
                assert window is not None

                record = await asyncio.wait_for(
                    outbound.deliver_whatsapp(
                        config, logical_key="task-result:1", user_id=USER,
                        text="the backup finished",
                    ),
                    timeout=5.0,
                )

                assert record.status == "failed"
                assert ledger_row(config, "task-result:1")["status"] == "failed"
                assert peer.types.count(proto.MSG_SEND) == 0, peer.types

    async def test_a_send_after_a_real_repair_settles_failed(
        self, config, sockets, monkeypatch,
    ):
        """The combination, which is the stage line's stated hazard: the latch
        really is cleared here, so the only thing keeping the row honest is the
        window arm. A case that opened a window by hand leaves the latch set
        and would pass on the old gate alone."""
        bind_user(config)
        async with running(config, sockets) as instance:
            use_bridge_as_adapter(monkeypatch, instance)
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)
                result = await instance.repair_session(USER)
            assert result.ok is True, result.message
            assert instance.status.fatal_is_permanent is False

            async with sidecar(instance, sockets):
                record = await asyncio.wait_for(
                    outbound.deliver_whatsapp(
                        config, logical_key="task-result:2", user_id=USER,
                        text="the backup finished",
                    ),
                    timeout=5.0,
                )

            assert record.status == "failed"
            assert ledger_row(config, "task-result:2")["status"] == "failed"

    async def test_a_send_during_a_forced_repair_settles_failed(
        self, config, sockets, monkeypatch,
    ):
        """**The span ahead of the window**, and under `force` it is the only
        thing standing in front of the ledger.

        The unforced sequence is covered by the fatal latch it has not cleared
        yet, which is why nothing showed this. Forced, the latch is absent by
        construction — that is what `force` means — so between
        `repair_session`'s first statement and the window there is no gate but
        `_repairing`: up to `sidecar_return_timeout + sidecar_stop_timeout`,
        75s at the shipped values, during which a send is written and then
        settled `unknown` by the very link drop this sequence asked for.

        **Driven with a sidecar connected and ignoring the frame**, which is
        the discriminating point and took a control to find. The first draft
        drove the widest part of the span — nothing connected — where `_send`
        already refuses definitely on its own "no writer" gate, so removing
        the `_repairing` arm left it green. Here the writer is live, so
        without that arm the line reaches the socket and settles `unknown` at
        `send_timeout`; the stop timeout is set above `send_timeout` so the
        sequence is still waiting while that happens.
        """
        bind_user(config)
        async with running(
            config, sockets, send_timeout=0.5, sidecar_stop_timeout=1.0,
        ) as instance:
            use_bridge_as_adapter(monkeypatch, instance)
            async with sidecar(
                instance, sockets, closes_on_shutdown=False,
            ) as peer:
                pending = asyncio.ensure_future(
                    instance.repair_session(USER, force=True),
                )
                # The frame has been written, so the sequence is in its drop
                # wait with the writer still live — no window, no latch.
                await wait_for(lambda: peer.shutdowns == 1, timeout=5.0)
                assert instance._repairing is True
                assert instance.pairing_window is None
                assert instance.status.fatal_is_permanent is False
                assert instance.status.connected is True

                record = await asyncio.wait_for(
                    outbound.deliver_whatsapp(
                        config, logical_key="task-result:6", user_id=USER,
                        text="the backup finished",
                    ),
                    timeout=5.0,
                )

                assert record.status == "failed"
                assert ledger_row(config, "task-result:6")["status"] == "failed"
                assert peer.types.count(proto.MSG_SEND) == 0, peer.types

                outcome = await asyncio.wait_for(pending, timeout=10.0)
                assert outcome.reason == PAIRING_STOP_TIMEOUT

    async def test_a_send_after_a_window_closed_unscanned_still_settles_failed(
        self, config, sockets, monkeypatch,
    ):
        """**The window is not the span the refusal needs to cover**, and this
        is the half review found missing.

        The window expires at its TTL; the latch stays clear for the life of
        the process, on a session directory this sequence emptied. So every
        later send goes to a sidecar restarting into an unpaired session and
        settles `unknown` indefinitely — the same regression the window arm
        exists to prevent, moved outside the window.

        **The case that stood here could not see it**, and that is the lesson
        rather than the bug: it had the fake answer `ok=True` and asserted
        `accepted`, which models a *paired* sidecar. The real one in this state
        has no credential, so the answer it gives is a failure or nothing at
        all — the fake was more capable than the thing it stood in for, which
        is `.claude/rules/testbed.md`'s recurring entry.

        The control is removing `_session_unpaired` from `_send`'s second
        arm: the row settles `unknown` and this goes red there specifically.
        """
        bind_user(config)
        async with running(config, sockets) as instance:
            use_bridge_as_adapter(monkeypatch, instance)
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)
                assert (await instance.repair_session(USER)).ok is True
                assert await instance.cancel_pairing() is True

            assert instance.pairing_window is None
            assert instance.status.fatal_is_permanent is False

            async with sidecar(
                instance, sockets, closes_on_shutdown=False,
            ) as peer:
                record = await asyncio.wait_for(
                    outbound.deliver_whatsapp(
                        config, logical_key="task-result:3", user_id=USER,
                        text="the backup finished",
                    ),
                    timeout=5.0,
                )

                assert record.status == "failed"
                assert ledger_row(config, "task-result:3")["status"] == "failed"
                assert peer.types.count(proto.MSG_SEND) == 0, peer.types

    async def test_a_send_on_a_bridge_that_never_repaired_is_unaffected(
        self, config, sockets, monkeypatch,
    ):
        """The control for the arms' placement, and it has to be a bridge that
        never repaired — which is what makes it a control rather than a second
        statement of the case above.

        A paired session reaches the socket and settles `accepted` exactly as
        it did before this stage, so neither arm is a blanket refusal wearing a
        pairing name. Here the fake answering `ok=True` is faithful: the
        session it stands for is open.
        """
        bind_user(config)
        async with running(config, sockets) as instance:
            use_bridge_as_adapter(monkeypatch, instance)
            async with sidecar(
                instance, sockets, closes_on_shutdown=False,
            ) as peer:
                sending = asyncio.ensure_future(
                    outbound.deliver_whatsapp(
                        config, logical_key="task-result:4", user_id=USER,
                        text="the backup finished",
                    ),
                )
                await wait_for(
                    lambda: peer.types.count(proto.MSG_SEND) == 1, timeout=5.0,
                )
                request = next(
                    payload
                    for _, payload in peer.frames
                    if payload["type"] == proto.MSG_SEND
                )
                await peer.say(
                    proto.MSG_SEND_RESULT,
                    request_id=request["request_id"],
                    ok=True,
                    message_id="BAE5CAFE",
                )
                record = await asyncio.wait_for(sending, timeout=5.0)

            assert record.status == "accepted"
            assert ledger_row(config, "task-result:4")["status"] == "accepted"

    async def test_a_ready_lifts_the_post_repair_refusal(
        self, config, sockets, monkeypatch,
    ):
        """A scan is the only thing that says the session is open again, so it
        is the only thing that lifts the refusal. Without this the flag would
        be a one-way door and a paired deployment could never send again."""
        bind_user(config)
        async with running(config, sockets) as instance:
            use_bridge_as_adapter(monkeypatch, instance)
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)
                assert (await instance.repair_session(USER)).ok is True

            async with sidecar(
                instance, sockets, closes_on_shutdown=False,
            ) as peer:
                await peer.say(proto.MSG_QR, qr="2@PAIRINGcode/abc==")
                await wait_for(lambda: instance.pairing_window.qr_seq == 1)
                await peer.say(proto.MSG_READY)
                await wait_for(lambda: instance.status.ready is True)

                sending = asyncio.ensure_future(
                    outbound.deliver_whatsapp(
                        config, logical_key="task-result:5", user_id=USER,
                        text="the backup finished",
                    ),
                )
                await wait_for(
                    lambda: peer.types.count(proto.MSG_SEND) == 1, timeout=5.0,
                )
                request = next(
                    payload
                    for _, payload in peer.frames
                    if payload["type"] == proto.MSG_SEND
                )
                await peer.say(
                    proto.MSG_SEND_RESULT,
                    request_id=request["request_id"],
                    ok=True,
                    message_id="BAE5CAFE",
                )
                record = await asyncio.wait_for(sending, timeout=5.0)

            assert record.status == "accepted"


# ---------------------------------------------------------------------------
# A directory with no credential in it
# ---------------------------------------------------------------------------


class TestASendAgainstADirectoryHoldingNoSession:
    """The two states `_send`'s post-repair latch could not reach, because the
    latch lives in memory and both of them outlive the process that set it.

    ISSUE-504 restored the refusal for the life of an *adopted* window. What it
    left uncovered is every send after that window is gone: a window that
    expired unscanned leaves the session directory emptied, a restart gives the
    new bridge a clear latch, and from then on every send reaches
    `writer.write`. The answer is a failure the sidecar cannot call definite,
    or no answer at all — both settle `unknown`, and `sent_whatsapp.logical_key`
    is UNIQUE with nothing deleting from that table, so each one is a task
    result, a confirmation prompt or an admin alert that can never be sent.

    A host that has never paired is the same shape with no re-pair behind it.
    ISSUE-506 asked whether the sidecar's own `if (!this.sock)` guard already
    answers that one definitely; it does not. `open_()` assigns `this.sock`
    synchronously from `makeWASocket` and the connection opens later, so the
    guard passes and every path past it is `definite: false` — a throw, a reply
    with no message id, or a hang the daemon ends at `send_timeout` with the
    write mark set. All three settle `unknown`, so the fix is one gate for both
    states: the directory is the evidence, and the bridge can read it itself.

    Each case asserts on the `sent_whatsapp` row rather than on a refusal, per
    the rule this surface already states, and each has a control: remove the
    `start()` latch and the row settles `unknown`.
    """

    async def test_a_send_after_a_restart_into_an_emptied_directory_fails(
        self, config, sockets, monkeypatch,
    ):
        """ISSUE-506 §1, and the restart is modelled as a second bridge over
        the same directory, which is what a scheduler restart is.

        The first bridge re-pairs, emptying the directory, and its window is
        cancelled unscanned — so the durable state a later adoption could read
        is gone and the credential is not coming back on its own. The second
        bridge starts over exactly that directory with everything in memory
        reset: no fatal latch, no window, no repair flag.
        """
        bind_user(config)
        async with running(config, sockets) as first:
            async with sidecar(first, sockets) as peer:
                await latch_fatal(first, peer)
                assert (await first.repair_session(USER)).ok is True
                assert await first.cancel_pairing() is True
        assert not dir_holds_a_session(sockets.session)

        async with running(config, sockets, paired=False) as second:
            use_bridge_as_adapter(monkeypatch, second)
            assert second.status.fatal_is_permanent is False
            assert second.pairing_window is None
            async with sidecar(
                second, sockets, closes_on_shutdown=False,
            ) as peer:
                record = await asyncio.wait_for(
                    outbound.deliver_whatsapp(
                        config, logical_key="task-result:10", user_id=USER,
                        text="the backup finished",
                    ),
                    timeout=5.0,
                )

            assert record.status == "failed"
            assert ledger_row(config, "task-result:10")["status"] == "failed"
            assert peer.types.count(proto.MSG_SEND) == 0, peer.types

    async def test_a_send_on_a_host_that_never_paired_fails(
        self, config, sockets, monkeypatch,
    ):
        """ISSUE-506 §2. No re-pair anywhere behind this one — the directory
        has simply never held a credential, which is every deployment that
        enables the surface before anybody scans a code."""
        bind_user(config)
        async with running(config, sockets, paired=False) as instance:
            use_bridge_as_adapter(monkeypatch, instance)
            async with sidecar(
                instance, sockets, closes_on_shutdown=False,
            ) as peer:
                record = await asyncio.wait_for(
                    outbound.deliver_whatsapp(
                        config, logical_key="task-result:11", user_id=USER,
                        text="the backup finished",
                    ),
                    timeout=5.0,
                )

            assert record.status == "failed"
            assert ledger_row(config, "task-result:11")["status"] == "failed"
            assert peer.types.count(proto.MSG_SEND) == 0, peer.types

    async def test_pre_pair_auth_state_still_reads_as_unpaired(
        self, config, sockets, monkeypatch,
    ):
        """**The axis the fix actually turns on, and the one a file-presence
        test gets wrong.**

        In both states above the sidecar is a unit of its own and is *up*,
        looping on a fresh code every twenty seconds against the directory this
        bridge is about to read, with `saveCreds` bound to `creds.update`. So
        the directory need not be empty: a Baileys release is free to persist
        noise keys, prekeys or an unregistered `creds.json` at any point in that
        loop, and every one of those is a file that is not a session anybody can
        send from. A predicate that counts files answers "paired" there and the
        latch is never set — in exactly the two scenarios it exists for, on the
        shape both deployments run.

        Nothing in any tier connects to WhatsApp, so which files Baileys leaves
        mid-pairing cannot be asserted here. What can be, and is, is that the
        gate reads the registration rather than the listing: an unregistered
        `creds.json` and a Signal key file are both refused.
        """
        bind_user(config)
        sockets.session.mkdir(parents=True, exist_ok=True)
        (sockets.session / "creds.json").write_text(
            '{"registered": false, "noiseKey": {"private": "x"}}',
        )
        (sockets.session / "pre-key-1.json").write_text('{"public": "y"}')
        assert dir_holds_a_session(sockets.session) is True

        async with running(config, sockets, paired=False) as instance:
            use_bridge_as_adapter(monkeypatch, instance)
            assert instance._session_unpaired is True
            async with sidecar(
                instance, sockets, closes_on_shutdown=False,
            ) as peer:
                record = await asyncio.wait_for(
                    outbound.deliver_whatsapp(
                        config, logical_key="task-result:14", user_id=USER,
                        text="the backup finished",
                    ),
                    timeout=5.0,
                )

            assert record.status == "failed"
            assert ledger_row(config, "task-result:14")["status"] == "failed"
            assert peer.types.count(proto.MSG_SEND) == 0, peer.types

    async def test_a_start_over_a_credential_does_not_latch(
        self, config, sockets, monkeypatch,
    ):
        """The no-false-positive control, and the reason the fixture writes the
        credential before `start()`.

        A paired deployment must be unaffected: the directory holds auth state
        at start, so nothing latches and the send crosses the socket exactly as
        it did before. Without this the two cases above would pass equally well
        against a bridge that had simply stopped sending.
        """
        bind_user(config)
        async with running(config, sockets) as instance:
            use_bridge_as_adapter(monkeypatch, instance)
            async with sidecar(
                instance, sockets, closes_on_shutdown=False,
            ) as peer:
                sending = asyncio.ensure_future(
                    outbound.deliver_whatsapp(
                        config, logical_key="task-result:12", user_id=USER,
                        text="the backup finished",
                    ),
                )
                await wait_for(
                    lambda: peer.types.count(proto.MSG_SEND) == 1, timeout=5.0,
                )
                request = next(
                    payload
                    for _, payload in peer.frames
                    if payload["type"] == proto.MSG_SEND
                )
                await peer.say(
                    proto.MSG_SEND_RESULT,
                    request_id=request["request_id"],
                    ok=True,
                    message_id="BAE5CAFE",
                )
                record = await asyncio.wait_for(sending, timeout=5.0)

            assert record.status == "accepted"
            assert ledger_row(config, "task-result:12")["status"] == "accepted"

    async def test_a_ready_lifts_the_latch_a_start_over_an_empty_directory_set(
        self, config, sockets, monkeypatch,
    ):
        """The third producer shares the one thing that clears the latch, so a
        host pairing for the first time can send the moment it is paired.

        Without this the refusal would be a one-way door for the life of the
        process: a deployment that enabled the surface, scanned a code and came
        up would keep answering `failed` until somebody restarted the daemon.
        """
        bind_user(config)
        async with running(config, sockets, paired=False) as instance:
            use_bridge_as_adapter(monkeypatch, instance)
            # Asserted, not assumed: without it this passes identically against
            # a `start()` that never latches, so it would be a live guard on the
            # clear and say nothing about the producer its name is about.
            assert instance._session_unpaired is True
            async with sidecar(
                instance, sockets, closes_on_shutdown=False,
            ) as peer:
                await peer.say(proto.MSG_READY)
                await wait_for(lambda: instance.status.ready is True)
                assert instance._session_unpaired is False

                sending = asyncio.ensure_future(
                    outbound.deliver_whatsapp(
                        config, logical_key="task-result:13", user_id=USER,
                        text="the backup finished",
                    ),
                )
                await wait_for(
                    lambda: peer.types.count(proto.MSG_SEND) == 1, timeout=5.0,
                )
                request = next(
                    payload
                    for _, payload in peer.frames
                    if payload["type"] == proto.MSG_SEND
                )
                await peer.say(
                    proto.MSG_SEND_RESULT,
                    request_id=request["request_id"],
                    ok=True,
                    message_id="BAE5CAFE",
                )
                record = await asyncio.wait_for(sending, timeout=5.0)

            assert record.status == "accepted"
            assert ledger_row(config, "task-result:13")["status"] == "accepted"


# ---------------------------------------------------------------------------
# The window the sequence leaves behind
# ---------------------------------------------------------------------------


class TestWhatTheSequenceLeavesOpen:
    """The result is what the durable row and the route read, so the fields
    matter as much as the side effects."""

    async def test_the_window_is_armed_and_says_it_is_waiting(
        self, config, sockets,
    ):
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)
                result = await instance.repair_session(USER)

            window = instance.pairing_window
            assert window is not None
            assert window.window_id == result.window_id
            assert window.requested_by == USER
            assert window.destructive is True
            assert window.state == pairing_relay.STATE_AWAITING_SIDECAR
            assert instance.status.pairing_state == (
                pairing_relay.STATE_AWAITING_SIDECAR
            )

    async def test_the_archived_path_survives_a_window_that_never_opened(
        self, config, sockets, monkeypatch,
    ):
        """A full-account credential has already moved by the time the window
        is armed, and `open_pairing_window` can answer `None`. A result that
        dropped `moved_to` there would leave an operator with two directories
        and nothing saying which holds their session."""
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as peer:
                await latch_fatal(instance, peer)

                async def refuse(requested_by, *, destructive=False):
                    return None

                monkeypatch.setattr(instance, "open_pairing_window", refuse)
                result = await instance.repair_session(USER)

            assert result.ok is False
            assert result.reason == PAIRING_NO_WINDOW
            assert result.moved_to is not None
            assert str(result.moved_to) in result.message
            assert (result.moved_to / "creds.json").read_text() == CREDS


class TestAdoptingAWindowAfterARestart:
    """`adopt_pairing_window`: the window rebuilt from the durable row.

    The process that archived the credential is gone; this one has the row and
    a sidecar that never stopped offering codes. Everything asserted here is
    about the *reconstruction* being the row's rather than a fresh window's —
    a minted deadline outlives the bound the durable row carries, and a minted
    id relays into a window no reader is watching.
    """

    async def test_it_arms_a_window_with_the_rows_id_and_deadline(
        self, config, sockets,
    ):
        async with running(config, sockets) as instance:
            window = await instance.adopt_pairing_window(
                "win-orphan", USER, time.time() + 120, destructive=True,
            )

            assert window is not None
            assert window.window_id == "win-orphan"
            assert window.requested_by == USER
            assert window.destructive is True
            assert 0 < window.expires_at_wall - time.time() <= 121
            assert instance.pairing_window is window

    async def test_the_next_qr_relays_into_the_adopted_window(
        self, config, sockets,
    ):
        """The point of adopting at all. Control: drop the arm and the code is
        discarded exactly as it was before anyone asked for one.
        """
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as peer:
                assert await instance.adopt_pairing_window(
                    "win-orphan", USER, time.time() + 120,
                ) is not None
                def relayed_code():
                    read = pairing_relay.read_relay(
                        instance.pairing_relay_path,
                        expected_window_id="win-orphan",
                    )
                    # The adopt publish lands first with no payload, so the
                    # wait is on the code rather than on the file existing.
                    return read if read and read.get("qr") else None

                await peer.say(proto.MSG_QR, qr="2@code-after-restart")
                published = await wait_for(relayed_code)

            assert published["state"] == pairing_relay.STATE_AWAITING_SCAN
            assert published["qr"] == "2@code-after-restart"

    async def test_a_scan_the_previous_process_relayed_still_reads_as_paired(
        self, config, sockets,
    ):
        """**A code relayed before the restart is durable evidence and has to
        survive the hop.** `_dispatch`'s `ready` branch reads `window.qr_seq`
        to tell a real pairing from a link blip re-announcing a working
        session, and an adopted window starts that counter at zero — so the
        exact sequence adoption exists for (a code relayed, the user scans, the
        scheduler dies before the `ready`) would close `paired` as `failed`,
        write that to the durable row and alert every admin to re-pair. An
        operator following that remedy archives the credential they had just
        paired. The row's own `awaiting_scan` is what says a code went out.

        Control: drop `codes_relayed` from `adopt_pairing_window` and this goes
        red on the outcome state.
        """
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as peer:
                assert await instance.adopt_pairing_window(
                    "win-orphan", USER, time.time() + 120, codes_relayed=True,
                ) is not None

                await peer.say(proto.MSG_READY)
                outcome = await wait_for(
                    lambda: instance.last_pairing_outcome,
                )

            assert outcome.window_id == "win-orphan"
            assert outcome.state == pairing_relay.STATE_PAIRED
            assert "paired" in outcome.message

    async def test_an_adopted_window_nobody_scanned_still_reads_as_failed(
        self, config, sockets,
    ):
        """The control for the case above, and the reason it is a flag rather
        than an unconditional seed: a window adopted while the row still said
        `awaiting_sidecar` has relayed nothing, so a `ready` there really is a
        reconnect of a working session and must not claim a pairing.
        """
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as peer:
                assert await instance.adopt_pairing_window(
                    "win-orphan", USER, time.time() + 120,
                ) is not None

                await peer.say(proto.MSG_READY)
                outcome = await wait_for(
                    lambda: instance.last_pairing_outcome,
                )

            assert outcome.state == pairing_relay.STATE_FAILED

    async def test_a_deadline_already_past_is_refused(self, config, sockets):
        """Adoption keeps the bound rather than extending it, so a row the
        deadline arm is about to close is never re-armed.
        """
        async with running(config, sockets) as instance:
            assert await instance.adopt_pairing_window(
                "win-old", USER, time.time() - 1,
            ) is None
            assert instance.pairing_window is None

    async def test_a_window_already_open_is_refused(self, config, sockets):
        async with running(config, sockets) as instance:
            live = await instance.open_pairing_window(USER)
            assert live is not None

            assert await instance.adopt_pairing_window(
                "win-orphan", "bob", time.time() + 120,
            ) is None
            assert instance.pairing_window is live

    async def test_a_session_that_is_already_up_is_refused(
        self, config, sockets,
    ):
        """**A send-ledger guard, not tidiness.** A `ready` clears the latch and
        nothing re-sends one until the link reconnects — so arming a window over
        an open session would set `_session_unpaired` with nothing left to
        lift it, and every later send would be refused for the life of the
        process. Control: drop the `self._status.ready` arm and this goes red.
        """
        async with running(config, sockets) as instance:
            async with sidecar(instance, sockets) as peer:
                await peer.say(proto.MSG_READY)
                await wait_for(lambda: instance.status.ready is True)

                assert await instance.adopt_pairing_window(
                    "win-orphan", USER, time.time() + 120,
                ) is None
                assert instance.pairing_window is None
                assert instance._session_unpaired is False

    async def test_a_send_during_an_adopted_window_settles_failed(
        self, config, sockets, monkeypatch,
    ):
        """The ledger property, asserted on the row rather than on a refusal.

        This process did not perform the repair, so it holds none of the state
        that stops a send reaching an emptied session — and `logical_key` is
        UNIQUE with nothing deleting from `sent_whatsapp`, so an `unknown` row
        is a task result that can never be sent. Control: drop
        `_session_unpaired = True` and the `_pairing_window` arm from
        `adopt_pairing_window` and the row settles `unknown`.
        """
        bind_user(config)
        async with running(config, sockets) as instance:
            use_bridge_as_adapter(monkeypatch, instance)
            async with sidecar(
                instance, sockets, closes_on_shutdown=False,
            ) as peer:
                assert await instance.adopt_pairing_window(
                    "win-orphan", USER, time.time() + 120,
                ) is not None

                record = await asyncio.wait_for(
                    outbound.deliver_whatsapp(
                        config, logical_key="task-result:504", user_id=USER,
                        text="the backup finished",
                    ),
                    timeout=5.0,
                )

                assert record.status == "failed"
                assert ledger_row(config, "task-result:504")["status"] == "failed"
                assert peer.types.count(proto.MSG_SEND) == 0, peer.types

    async def test_the_latch_survives_the_window_expiring(
        self, config, sockets, monkeypatch,
    ):
        """The tail the window arm does not cover: a code nobody scanned. The
        window closes at its TTL and every later send still has to settle
        `failed` rather than `unknown`.
        """
        bind_user(config)
        async with running(config, sockets) as instance:
            use_bridge_as_adapter(monkeypatch, instance)
            async with sidecar(
                instance, sockets, closes_on_shutdown=False,
            ) as peer:
                assert await instance.adopt_pairing_window(
                    "win-orphan", USER, time.time() + 120,
                ) is not None
                assert await instance.cancel_pairing() is True
                assert instance.pairing_window is None

                record = await asyncio.wait_for(
                    outbound.deliver_whatsapp(
                        config, logical_key="task-result:505", user_id=USER,
                        text="the backup finished",
                    ),
                    timeout=5.0,
                )

                assert record.status == "failed"
                assert ledger_row(config, "task-result:505")["status"] == "failed"
                assert peer.types.count(proto.MSG_SEND) == 0, peer.types
