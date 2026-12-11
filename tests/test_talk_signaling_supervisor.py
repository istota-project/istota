"""The supervisor: the watcher set, the queue, and the shape `doctor` reads.

Three properties this file exists for, none of which the protocol tests can
see because none of them is about a frame:

- **A watcher may only join a token the current listing returned.** Nextcloud
  does *not* hand this property over: `ParticipantService::joinRoom` self-enrols
  the caller in a listable group room and in any public one, so
  `participants/active` on an arbitrary token is not guaranteed to fail — it can
  quietly make istota a participant. The only source of tokens is the bot's own
  conversation listing, and that is ours to maintain.
- **The coalescing rule, with its error contract.** N events during one
  in-flight fetch cost one more fetch, and a *failed* fetch preserves the dirty
  bit. Clearing in-flight only on the success path strands the room for the life
  of the process and nothing notices, because the socket is fine.
- **`stats()` produces what `doctor` reads.** Every earlier test of
  `talk.signaling_watchers` drove it through a registered stats source rather
  than a real supervisor, so this is the first place the two meet.
"""

import asyncio
import contextlib
import json
import time

import httpx
import pytest
from unittest.mock import AsyncMock, patch

from istota import db, doctor
from istota.config import (
    Config,
    NextcloudConfig,
    SchedulerConfig,
    TalkConfig,
    TalkSignalingConfig,
    UserConfig,
)
from istota.transport.talk import inbound as poller
from istota.transport.talk import signaling as sig
from istota.transport.talk.supervisor import SignalingSupervisor


@pytest.fixture(autouse=True)
def _reset_module_state():
    poller._participant_cache.clear()
    poller._conversation_cache = None
    poller._dm_token_cache.clear()
    poller._last_full_sweep = None
    sig.clear_stats_source()
    yield
    poller._participant_cache.clear()
    poller._conversation_cache = None
    poller._dm_token_cache.clear()
    poller._last_full_sweep = None
    sig.clear_stats_source()


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "test.db"
    db.init_db(path)
    cfg = Config()
    cfg.db_path = path
    cfg.temp_dir = tmp_path / "temp"
    cfg.temp_dir.mkdir(exist_ok=True)
    cfg.skills_dir = tmp_path / "skills"
    cfg.skills_dir.mkdir(exist_ok=True)
    cfg.talk = TalkConfig(
        enabled=True, bot_username="istota",
        signaling=TalkSignalingConfig(enabled=True, room_sync_interval=300),
    )
    cfg.nextcloud = NextcloudConfig(
        url="https://nc.test", username="istota", app_password="pass",
    )
    cfg.users = {"alice": UserConfig()}
    cfg.scheduler = SchedulerConfig()
    return cfg


def _client(conversations=None):
    client = AsyncMock()
    client.list_conversations = AsyncMock(return_value=conversations or [])
    client.get_participants = AsyncMock(return_value=[])
    client.fetch_chat_history = AsyncMock(return_value=[])
    client.get_latest_message_id = AsyncMock(return_value=500)
    client.poll_messages = AsyncMock(return_value=[])
    client.fetch_messages_since = AsyncMock(return_value=[])
    client.join_room_session = AsyncMock(return_value="talk-session-1")
    client.get_signaling_settings = AsyncMock(return_value={
        "server": "https://hpb.test/standalone-signaling",
        "signalingMode": "external",
        "helloAuthParams": {"2.0": {"token": "jwt"}},
        "userId": "istota",
    })
    return client


def _supervisor(config, client):
    return SignalingSupervisor(config, client_factory=lambda _c: client)


async def _named_task(name, *, timeout):
    """The running task with this name, or fail. Bounded rather than spun."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for task in asyncio.all_tasks():
            if task.get_name() == name and not task.done():
                return task
        await asyncio.sleep(0.005)
    raise AssertionError(f"no running task named {name!r}")


class TestTheWatcherSetIsClosedOverTheListing:
    """A token the listing did not return is never joined."""

    @pytest.mark.asyncio
    async def test_a_token_outside_the_live_set_is_refused(self, config):
        client = _client([
            {"token": "mine", "type": 2, "displayName": "team",
             "lastMessage": {"id": 10}},
        ])
        sup = _supervisor(config, client)
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "mine", 10)

        await sup.reconcile()
        assert sup.stats()["watchers"] == 1

        # A public or listable room the bot is not in. Nextcloud would accept
        # the POST and enrol it; this is the guard that never issues one.
        with pytest.raises(Exception):
            await sup.join_room_session("someone-elses-room")

        assert client.join_room_session.await_count == 0
        assert sup.stats()["refused_joins"] == 1

        await sup._stop_watcher("mine")

    @pytest.mark.asyncio
    async def test_a_watched_token_is_joined(self, config):
        """The control for the test above: the guard passes a live token."""
        client = _client([
            {"token": "mine", "type": 2, "lastMessage": {"id": 10}},
        ])
        sup = _supervisor(config, client)
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "mine", 10)

        await sup.reconcile()
        assert await sup.join_room_session("mine") == "talk-session-1"
        assert client.join_room_session.await_args.args == ("mine",)

        await sup._stop_watcher("mine")

    @pytest.mark.asyncio
    async def test_an_event_naming_another_room_is_dropped(self, config):
        """A watcher holds one room; a frame naming another is not acted on."""
        client = _client([
            {"token": "a", "type": 2, "lastMessage": {"id": 10}},
            {"token": "b", "type": 2, "lastMessage": {"id": 10}},
        ])
        sup = _supervisor(config, client)
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "a", 10)
            db.set_talk_poll_state(conn, "b", 10)

        await sup.reconcile()
        sup._dirty.clear()

        sup.mark_dirty("b", watcher_token="a")
        assert sup._dirty == {}
        assert sup.stats()["foreign_room_events"] == 1

        sup.mark_dirty("nowhere", watcher_token="nowhere")
        assert sup._dirty == {}
        assert sup.stats()["unknown_room_events"] == 1

        for token in ("a", "b"):
            await sup._stop_watcher(token)


class TestACursorlessRoomGetsNoWatcher:
    """Catch-up reads forward from the cursor; a NULL one reads from zero."""

    @pytest.mark.asyncio
    async def test_a_room_whose_cursor_init_failed_is_not_watched(self, config):
        client = _client([
            {"token": "grp", "type": 2, "lastMessage": {"id": 10}},
        ])
        client.get_latest_message_id = AsyncMock(
            side_effect=RuntimeError("nextcloud is down"),
        )
        sup = _supervisor(config, client)

        await sup.reconcile()

        assert sup.stats()["watchers"] == 0
        assert client.join_room_session.await_count == 0


class TestTheCoalescingQueue:
    """One in-flight fetch per room, and a `finally` that always clears it."""

    def _armed(self, monkeypatch, *, fail=False):
        """Install a fetch that blocks until the test lets it finish."""
        import istota.transport.talk.supervisor as mod

        started = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def fetch(_config, token, *, conv_type, display_name, client=None):
            calls.append(token)
            started.set()
            await release.wait()
            if fail:
                raise RuntimeError("the results transaction rolled back")
            return []

        monkeypatch.setattr(mod, "poll_one_conversation", fetch)
        return started, release, calls

    @pytest.mark.asyncio
    async def test_n_events_during_a_fetch_cost_exactly_one_more(
        self, config, monkeypatch,
    ):
        client = _client([
            {"token": "grp", "type": 2, "lastMessage": {"id": 10}},
        ])
        sup = _supervisor(config, client)
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "grp", 10)
        await sup.reconcile()
        sup._dirty.clear()

        started, release, calls = self._armed(monkeypatch)
        try:
            sup.mark_dirty("grp")
            drain = asyncio.create_task(sup._drain_loop())
            await asyncio.wait_for(started.wait(), timeout=5)

            # Ten more events while the first fetch is still running.
            for _ in range(10):
                sup.mark_dirty("grp")
            assert sup._inflight == {"grp"}

            release.set()
            # Let the first fetch finish and the pass pick up the dirty bit.
            for _ in range(50):
                await asyncio.sleep(0)
                if len(calls) > 1:
                    break

            assert calls == ["grp", "grp"], calls
            assert sup._dirty == {}
            assert sup._inflight == set()
        finally:
            drain.cancel()
            with pytest.raises(asyncio.CancelledError):
                await drain
            await sup._stop_watcher("grp")

    @pytest.mark.asyncio
    async def test_a_failed_fetch_preserves_the_dirty_bit(
        self, config, monkeypatch,
    ):
        client = _client([
            {"token": "grp", "type": 2, "lastMessage": {"id": 10}},
        ])
        sup = _supervisor(config, client)
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "grp", 10)
        await sup.reconcile()
        sup._dirty.clear()

        started, release, calls = self._armed(monkeypatch, fail=True)
        try:
            sup.mark_dirty("grp")
            marked_at = sup._dirty["grp"]
            release.set()
            await sup._drain_once()

            assert calls == ["grp"]
            # In-flight cleared in the `finally` — the room is not stranded.
            assert sup._inflight == set()
            # Dirty bit preserved, with its original stamp, so the age is how
            # long the room has been owed a fetch.
            assert sup._dirty == {"grp": marked_at}
            assert sup.stats()["fetch_failures"] == 1

            # `calls == ["grp"]` above is the within-pass half: `_drain_once`
            # returned rather than picking the room straight back up, which is
            # what stops "preserve the dirty bit" becoming a hot loop against a
            # transaction that just raised. A *later* pass does retry it, which
            # is the point of preserving it at all.
            await sup._drain_once()
            assert calls == ["grp", "grp"]
        finally:
            await sup._stop_watcher("grp")

    @pytest.mark.asyncio
    async def test_a_stale_dirty_bit_is_counted_for_doctor(self, config):
        client = _client([
            {"token": "grp", "type": 2, "lastMessage": {"id": 10}},
        ])
        sup = _supervisor(config, client)
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "grp", 10)
        await sup.reconcile()

        sup._dirty["grp"] = time.monotonic() - 10_000
        assert sup.stats()["stale_dirty"] == 1

        await sup._stop_watcher("grp")


class TestTheStatsShapeIsTheOneDoctorReads:
    """The first place a real supervisor meets the check that reads it."""

    @pytest.mark.asyncio
    async def test_doctor_reads_a_live_supervisor(self, config):
        client = _client([
            {"token": "a", "type": 2, "lastMessage": {"id": 10}},
            {"token": "b", "type": 2, "lastMessage": {"id": 10}},
        ])
        sup = _supervisor(config, client)
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "a", 10)
            db.set_talk_poll_state(conn, "b", 10)
        await sup.reconcile()

        sig.set_stats_source(sup.stats)
        try:
            stats = sig.read_stats()
            assert stats["watchers"] == 2
            assert stats["connected"] == 0
            assert sorted(stats["disconnected"]) == ["a", "b"]
            assert stats["rooms_behind"] == 0

            result = doctor.check_signaling_watchers(config, probe=False)
            assert result.name == "talk.signaling_watchers"
            # Two watchers, neither connected yet — the check has to say so
            # rather than skipping or crashing on a shape it did not expect.
            assert result.status == doctor.WARN
            assert "0 of 2 watchers connected" in result.detail

            # Connected, and the same check goes green off the same object.
            for watcher in sup._watchers.values():
                watcher.connected = True
            assert doctor.check_signaling_watchers(
                config, probe=False,
            ).status == doctor.OK
        finally:
            sig.clear_stats_source()
            for token in ("a", "b"):
                await sup._stop_watcher(token)

    @pytest.mark.asyncio
    async def test_rooms_behind_is_the_listing_comparison(self, config):
        """The one number that distinguishes a stream from its safety net."""
        client = _client([
            {"token": "grp", "type": 2, "lastMessage": {"id": 900}},
        ])
        sup = _supervisor(config, client)
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "grp", 10)

        await sup.reconcile()
        await sup.reconcile()

        assert sup.stats()["rooms_behind"] == 1
        # And the room was queued rather than fetched inside the pass: the
        # reconciler applies the writes and hands the fetch to the drain.
        assert "grp" in sup._dirty
        assert client.poll_messages.await_count == 0

        await sup._stop_watcher("grp")


class TestTheSettingsFetchIsSharedAcrossABurst:
    @pytest.mark.asyncio
    async def test_n_watchers_reconnecting_make_one_settings_call(self, config):
        client = _client()
        sup = _supervisor(config, client)

        results = await asyncio.gather(*[sup.settings() for _ in range(20)])

        assert client.get_signaling_settings.await_count == 1
        assert all(s is results[0] for s in results)
        assert results[0].server == "https://hpb.test/standalone-signaling"

    @pytest.mark.asyncio
    async def test_a_refused_token_forces_exactly_one_refetch(self, config):
        client = _client()
        sup = _supervisor(config, client)

        first = await sup.settings()
        # Twenty watchers refused with the same stale object refetch once
        # between them, which is the hourly-ingress-drop shape.
        again = await asyncio.gather(
            *[sup.settings(discard=first) for _ in range(20)]
        )

        assert client.get_signaling_settings.await_count == 2
        assert all(s is again[0] for s in again)
        assert again[0] is not first

    @pytest.mark.asyncio
    async def test_a_deployment_with_no_hpb_is_a_watcher_fault(self, config):
        client = _client()
        client.get_signaling_settings = AsyncMock(return_value={
            "server": "", "signalingMode": "internal", "helloAuthParams": {},
        })
        sup = _supervisor(config, client)

        with pytest.raises(RuntimeError, match="internal signaling mode"):
            await sup.settings()


class _Closed(Exception):
    """What a fake socket raises when its script runs out."""


class _FakeWS:
    """A scripted WebSocket. Records what was sent; hands back what was set."""

    def __init__(self, frames, *, hang_after=False):
        self._frames = list(frames)
        self._hang_after = hang_after
        self.sent = []
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True
        return False

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def recv(self):
        if self._frames:
            return json.dumps(self._frames.pop(0))
        if self._hang_after:
            await asyncio.Event().wait()
        raise _Closed("the server went away")


_WELCOME = {"type": "welcome", "welcome": {
    "version": "2.1.1", "features": ["hello-v2", "chat-relay"],
}}
_HELLO_OK = {"type": "hello", "hello": {
    "sessionid": "public-session", "resumeid": "RESUME-SECRET",
}}
_ROOM_OK = {"type": "room", "room": {"roomid": "grp"}}


def _event(token="grp", comment=True):
    chat = {"refresh": True}
    if comment:
        chat = {"refresh": True, "comment": {"id": 7, "message": "hi"}}
    return {"type": "event", "event": {
        "target": "room", "type": "message",
        "message": {"roomid": token, "data": {"type": "chat", "chat": chat}},
    }}


async def _armed_supervisor(config, client, frames, *, hang_after=False):
    """A supervisor with one live room and a scripted socket for it."""
    ws = _FakeWS(frames, hang_after=hang_after)
    sup = SignalingSupervisor(
        config, client_factory=lambda _c: client, connect=lambda _url: ws,
    )
    sup._live = {"grp"}
    sup._watchable = {"grp"}
    sup._context = {"grp": poller.RoomContext(conv_type=2, display_name="team")}
    return sup, ws


class TestTheConnectionLifecycle:
    @pytest.mark.asyncio
    async def test_one_session_hellos_joins_catches_up_and_consumes(
        self, config,
    ):
        from istota.transport.talk.supervisor import RoomWatcher

        client = _client()
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "grp", 41)
        sup, ws = await _armed_supervisor(
            config, client, [_WELCOME, _HELLO_OK, _ROOM_OK, _event()],
        )
        watcher = RoomWatcher(sup, "grp")

        with pytest.raises(_Closed):
            await watcher._session()

        hello, join = ws.sent
        assert hello["type"] == "hello"
        assert hello["hello"]["version"] == "2.0"
        assert hello["hello"]["features"] == ["chat-relay"]
        assert "internal-incall" not in hello["hello"]["features"]
        assert join["room"] == {"roomid": "grp", "sessionid": "talk-session-1"}

        # Catch-up is `fetch_messages_since`, from the cursor. `poll_messages`
        # would hold a Nextcloud worker for 30s on every reconnect, and the
        # ingress drops every connection hourly.
        assert client.fetch_messages_since.await_count == 1
        assert client.fetch_messages_since.await_args.kwargs["since_id"] == 41
        assert client.poll_messages.await_count == 0

        # The event triggered a fetch rather than being consumed as a payload.
        assert "grp" in sup._dirty
        assert sup.stats()["comment_events"] == 1

    @pytest.mark.asyncio
    async def test_no_such_room_is_retried_once_with_a_fresh_session(
        self, config,
    ):
        from istota.transport.talk.supervisor import RoomWatcher

        client = _client()
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "grp", 41)
        refusal = {"type": "error", "error": {
            "code": "no_such_room", "message": "No such room",
        }}
        sup, ws = await _armed_supervisor(
            config, client, [_WELCOME, _HELLO_OK, refusal, _ROOM_OK],
        )
        watcher = RoomWatcher(sup, "grp")

        with pytest.raises(_Closed):
            await watcher._session()

        # A stale Talk session is the likely cause after an outage, and the fix
        # is a fresh `participants/active` rather than a fresh token.
        assert client.join_room_session.await_count == 2

    @pytest.mark.asyncio
    async def test_a_second_no_such_room_stops_the_watcher(self, config):
        from istota.transport.talk.supervisor import RoomWatcher, WatcherFatal

        client = _client()
        refusal = {"type": "error", "error": {"code": "no_such_room"}}
        sup, ws = await _armed_supervisor(
            config, client, [_WELCOME, _HELLO_OK, refusal, refusal],
        )
        watcher = RoomWatcher(sup, "grp")

        with pytest.raises(WatcherFatal):
            await watcher._session()

        # Guarded against a loop by the recovery budget, not by a comment. The
        # room is left to the next reconciliation to decide.
        assert client.join_room_session.await_count == 2

    @pytest.mark.asyncio
    async def test_invalid_backend_is_fatal_rather_than_retried(self, config):
        from istota.transport.talk.supervisor import RoomWatcher, WatcherFatal

        client = _client()
        refusal = {"type": "error", "error": {
            "code": "invalid_backend", "message": "Unsupported backend",
        }}
        sup, ws = await _armed_supervisor(config, client, [_WELCOME, refusal])
        watcher = RoomWatcher(sup, "grp")

        with pytest.raises(WatcherFatal):
            await watcher._session()
        assert client.join_room_session.await_count == 0

    @pytest.mark.asyncio
    async def test_a_refused_resume_falls_back_to_a_full_hello(self, config):
        from istota.transport.talk.supervisor import RoomWatcher

        client = _client()
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "grp", 41)
        gone = {"type": "error", "error": {"code": "no_such_session"}}
        sup, ws = await _armed_supervisor(
            config, client, [_WELCOME, gone, _HELLO_OK, _ROOM_OK],
        )
        watcher = RoomWatcher(sup, "grp")
        watcher._state.resume_id = "STALE-RESUME"

        with pytest.raises(_Closed):
            await watcher._session()

        resume, hello, _join = ws.sent
        assert resume["hello"] == {"version": "1.0", "resumeid": "STALE-RESUME"}
        assert hello["hello"]["version"] == "2.0"

    @pytest.mark.asyncio
    async def test_cancellation_is_re_raised_rather_than_backed_off(
        self, config,
    ):
        """A watcher that folded cancellation into its own retry loop would
        outlive `AsyncRuntime.stop`'s budget, after which the cleanup hooks
        close the shared TalkClient under a request it is still awaiting."""
        from istota.transport.talk.supervisor import RoomWatcher

        client = _client()
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "grp", 41)
        sup, ws = await _armed_supervisor(
            config, client, [_WELCOME, _HELLO_OK, _ROOM_OK], hang_after=True,
        )
        watcher = RoomWatcher(sup, "grp")

        task = asyncio.create_task(watcher.run())
        for _ in range(100):
            await asyncio.sleep(0)
            if watcher.connected:
                break
        assert watcher.connected

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)

    @pytest.mark.asyncio
    async def test_no_per_connection_credential_reaches_a_log_record(
        self, config, caplog,
    ):
        """The JWT, the v1 ticket and the resumeid, at DEBUG, over a real run.

        The `resumeid` is the one most easily overlooked: it authenticates a
        full session resume, room membership included, for its 30-second
        window.
        """
        from istota.transport.talk.supervisor import RoomWatcher

        client = _client()
        client.get_signaling_settings = AsyncMock(return_value={
            "server": "https://hpb.test/standalone-signaling",
            "signalingMode": "external",
            "helloAuthParams": {
                "1.0": {"userid": "istota", "ticket": "V1-TICKET-FIXTURE"},
                "2.0": {"token": "JWT-FIXTURE"},
            },
        })
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "grp", 41)
        sup, ws = await _armed_supervisor(
            config, client, [_WELCOME, _HELLO_OK, _ROOM_OK, _event()],
        )
        watcher = RoomWatcher(sup, "grp")

        with caplog.at_level("DEBUG"):
            with pytest.raises(_Closed):
                await watcher._session()

        blob = "\n".join(
            r.getMessage() for r in caplog.records
        ) + "\n".join(str(r.args) for r in caplog.records)
        for secret in ("JWT-FIXTURE", "V1-TICKET-FIXTURE", "RESUME-SECRET"):
            assert secret not in blob, secret
        # The public session id is not a credential and is what makes a
        # connection traceable at all, so it is deliberately present.
        assert "public-session" in blob


class TestWhatTheReviewFound:
    """Cases added from the Stage 3 review, each pinning one finding."""

    @pytest.mark.asyncio
    async def test_a_cursorless_room_is_fetched_but_not_reported_behind(
        self, config,
    ):
        """`rooms_behind` is a diagnostic, not the work list.

        An empty group room never acquires a cursor, so the gate un-gates it on
        every pass — for want of anything to compare against, not because it is
        behind. Counting it would have `doctor` report the event stream as
        failing for ever on a deployment where it works.
        """
        client = _client([
            {"token": "empty", "type": 2, "lastMessage": {"id": 0}},
        ])
        client.get_latest_message_id = AsyncMock(return_value=None)
        sup = _supervisor(config, client)

        await sup.reconcile()

        with db.get_db(config.db_path) as conn:
            assert db.get_talk_poll_state(conn, "empty") is None
        # Still fetched, so a first message is not missed…
        assert "empty" in sup._dirty
        # …and not reported as evidence the stream has stopped delivering.
        assert sup.stats()["rooms_behind"] == 0

    @pytest.mark.asyncio
    async def test_a_room_genuinely_behind_is_reported(self, config):
        """The control for the case above."""
        client = _client([
            {"token": "grp", "type": 2, "lastMessage": {"id": 900}},
        ])
        sup = _supervisor(config, client)
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "grp", 10)

        await sup.reconcile()
        await sup.reconcile()
        assert sup.stats()["rooms_behind"] == 1

        await sup._stop_watcher("grp")

    @pytest.mark.asyncio
    async def test_the_first_pass_after_start_is_catch_up(self, config):
        """A room that took a message while the daemon was down is behind on
        the first pass. The boot-time doctor run reads it a second later, so
        counting it warned on every restart."""
        client = _client([
            {"token": "grp", "type": 2, "lastMessage": {"id": 900}},
        ])
        sup = _supervisor(config, client)
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "grp", 10)

        await sup.reconcile()
        stats = sup.stats()
        assert stats["rooms_behind"] == 0
        assert stats["caught_up_at_start"] == 1
        # Still fetched: catch-up is the safety net doing its job.
        assert "grp" in sup._dirty

        sig.set_stats_source(sup.stats)
        try:
            assert "behind their cursor" not in doctor.check_signaling_watchers(
                config, probe=False,
            ).detail
        finally:
            sig.clear_stats_source()
            await sup._stop_watcher("grp")

    @pytest.mark.asyncio
    async def test_catch_up_defers_to_an_in_flight_drain_fetch(self, config):
        """Both read the cursor, release the lock, fetch, then process.

        A reconnect landing while a drain fetch is in flight would otherwise
        read the same cursor and run the filter chain over the same messages
        twice — and `dispatch_command`, the confirmation ack, the `!model`
        usage reply and the channel-gate notice are none of them idempotent.
        """
        client = _client([
            {"token": "grp", "type": 2, "lastMessage": {"id": 10}},
        ])
        sup = _supervisor(config, client)
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "grp", 10)
        await sup.reconcile()
        sup._dirty.clear()

        sup._inflight.add("grp")
        await sup.catch_up("grp")

        assert client.fetch_messages_since.await_count == 0
        assert sup.stats()["catch_up_deferred"] == 1
        # Not lost: handed to the drain, which reads from the cursor anyway.
        assert "grp" in sup._dirty

        await sup._stop_watcher("grp")

    @pytest.mark.asyncio
    async def test_catch_up_takes_the_in_flight_flag_and_releases_it(
        self, config,
    ):
        client = _client([
            {"token": "grp", "type": 2, "lastMessage": {"id": 10}},
        ])
        sup = _supervisor(config, client)
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "grp", 10)
        await sup.reconcile()

        seen = []

        async def fetch_since(token, since_id, **_kw):
            seen.append(sorted(sup._inflight))
            return []

        client.fetch_messages_since = AsyncMock(side_effect=fetch_since)
        await sup.catch_up("grp")

        assert seen == [["grp"]]
        assert sup._inflight == set()

        await sup._stop_watcher("grp")

    @pytest.mark.asyncio
    async def test_a_fatally_stopped_watcher_is_not_restarted_every_pass(
        self, config,
    ):
        """`WatcherFatal` means it will not fix itself.

        Restarting on the reconciliation interval would be the churn the class
        exists to avoid: a settings fetch, a `participants/active` POST and a
        connect per room every five minutes, with `doctor` reporting watchers
        that are trying rather than one that cannot work.
        """
        from istota.transport.talk.supervisor import RoomWatcher

        client = _client([
            {"token": "grp", "type": 2, "lastMessage": {"id": 10}},
        ])
        sup = _supervisor(config, client)
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "grp", 10)
        await sup.reconcile()

        # Stand in for a watcher that ended on `invalid_backend`.
        task = sup._tasks["grp"]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        sup._watchers["grp"].fatal = True

        await sup.reconcile()
        assert sup.stats()["watchers_fatal"] == 1
        assert "grp" not in sup._tasks
        assert sup.stats().get("watchers_restarted", 0) == 0

        # …and tried again once the hold-off has passed, so an operator who
        # fixes the deployment needs no daemon restart.
        sup._fatal_until["grp"] = time.monotonic() - 1
        await sup.reconcile()
        assert isinstance(sup._watchers.get("grp"), RoomWatcher)
        assert sup.stats()["watchers_retried_after_fatal"] == 1

        await sup._stop_watcher("grp")

    @pytest.mark.asyncio
    async def test_a_dead_drain_is_noticed_and_restarted(
        self, config, monkeypatch,
    ):
        """A drain that died takes the whole trigger path with it, invisibly:
        every counter `doctor` reads stays healthy while `mark_dirty` sets an
        event nobody is waiting on. Nothing retrieves its exception either."""
        import istota.transport.talk.supervisor as mod

        # The reconcile interval is clamped to a floor so a nonsense config
        # cannot make a busy loop; this test needs the loop to come round
        # several times inside a second.
        monkeypatch.setattr(mod, "_MIN_SYNC_INTERVAL_SECONDS", 0.005)
        config.talk.signaling.room_sync_interval = 0

        client = _client([])
        sup = _supervisor(config, client)

        run = asyncio.create_task(sup.run())
        try:
            drain = await _named_task("talk-signaling-drain", timeout=2)
            drain.cancel()

            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if sup.stats().get("drain_restarted"):
                    break
                await asyncio.sleep(0.005)

            assert sup.stats().get("drain_restarted") == 1
            fresh = await _named_task("talk-signaling-drain", timeout=2)
            assert fresh is not drain and not fresh.done()
        finally:
            sup.stop()
            run.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await run

    @pytest.mark.asyncio
    async def test_stats_survives_a_mapping_mutated_while_it_reads(
        self, config,
    ):
        """`read_stats` catches a raise and returns None, which `doctor` shows
        as "no supervisor in this process" — a misreport on a healthy
        deployment. So `stats()` snapshots before it walks anything."""
        client = _client([
            {"token": "grp", "type": 2, "lastMessage": {"id": 10}},
        ])
        sup = _supervisor(config, client)
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "grp", 10)
        await sup.reconcile()

        sig.set_stats_source(sup.stats)
        try:
            for i in range(200):
                sup._dirty[f"room-{i}"] = time.monotonic()
                assert sig.read_stats() is not None
        finally:
            sig.clear_stats_source()
            await sup._stop_watcher("grp")

    @pytest.mark.asyncio
    async def test_talk_being_unusable_is_not_counted_as_an_outage(
        self, config,
    ):
        config.nextcloud.url = ""
        sup = _supervisor(config, _client([]))

        await sup.reconcile()

        assert sup.stats()["reconcile_unconfigured"] == 1
        assert sup.stats().get("reconcile_failures", 0) == 0


class TestDoctorReadsTheStrandedCount:
    @pytest.mark.asyncio
    async def test_a_stale_dirty_bit_reaches_the_check(self, config):
        client = _client([
            {"token": "grp", "type": 2, "lastMessage": {"id": 10}},
        ])
        sup = _supervisor(config, client)
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "grp", 10)
        await sup.reconcile()
        for watcher in sup._watchers.values():
            watcher.connected = True
        sup._dirty["grp"] = time.monotonic() - 10_000

        sig.set_stats_source(sup.stats)
        try:
            result = doctor.check_signaling_watchers(config, probe=False)
            assert result.status == doctor.WARN
            assert "waiting on a triggered fetch" in result.detail
        finally:
            sig.clear_stats_source()
            await sup._stop_watcher("grp")


def _http_error(status: int) -> "httpx.HTTPStatusError":
    """What `raise_for_status()` raises, built the way httpx builds it."""
    request = httpx.Request(
        "POST", "https://nc.test/ocs/v2.php/apps/spreed/api/v4/room"
                "/grp/participants/active",
    )
    return httpx.HTTPStatusError(
        f"{status}", request=request,
        response=httpx.Response(status, request=request),
    )


class TestADepartedRoomStopsItsWatcher:
    """ISSUE-414: a 404 from `participants/active` used to retry for ever.

    Nextcloud answers 404 for a room deleted between reconciliation passes.
    `raise_for_status()` raises `HTTPStatusError`, which fell into `run`'s
    generic `except Exception` and reconnected on the backoff indefinitely —
    and every attempt was another bruteforce-throttler attempt against the
    `talkRoomToken` action, which `SignalingController::getSettings` declares
    too. So one dead room bought a pre-controller sleep on the settings fetch
    for *every* room, climbing to the 25s cap and never recovering, because
    `joinRoom` resets the delay only on a successful join. Measured: a 200 on
    the unannotated `/room` listing at 0.31s while the annotated settings call
    took 25.31s and the 404 itself took 50.32s.
    """

    @pytest.mark.asyncio
    async def test_a_404_join_is_fatal_rather_than_a_disconnect(self, config):
        from istota.transport.talk.supervisor import RoomWatcher, WatcherFatal

        client = _client()
        client.join_room_session = AsyncMock(side_effect=_http_error(404))
        sup, ws = await _armed_supervisor(
            config, client, [_WELCOME, _HELLO_OK, _ROOM_OK],
        )
        watcher = RoomWatcher(sup, "grp")

        with pytest.raises(WatcherFatal):
            await watcher._session()

        assert client.join_room_session.await_count == 1
        assert sup.stats()["departed_rooms"] == 1

    @pytest.mark.asyncio
    async def test_the_watcher_stops_instead_of_climbing_the_ladder(
        self, config,
    ):
        """The property the issue is actually about, driven through `run`.

        `_session` raising is not enough on its own: the unbounded loop was in
        `run`, so this is the assertion that distinguishes one attempt from a
        ladder. Bounded rather than spun — a first reconnect waits 1-2s, so a
        watcher still retrying cannot return inside this timeout.
        """
        from istota.transport.talk.supervisor import RoomWatcher

        client = _client()
        client.join_room_session = AsyncMock(side_effect=_http_error(404))
        sup, ws = await _armed_supervisor(
            config, client, [_WELCOME, _HELLO_OK, _ROOM_OK],
        )
        watcher = RoomWatcher(sup, "grp")

        await asyncio.wait_for(watcher.run(), timeout=1.0)

        assert watcher.fatal is True
        assert client.join_room_session.await_count == 1

    @pytest.mark.asyncio
    async def test_a_500_is_still_a_retryable_disconnect(self, config):
        """The arm is scoped to 404, and this is what says so.

        A blanket "any HTTP error is fatal" would park a watcher for the whole
        `_FATAL_RETRY_SECONDS` hold-off on a Nextcloud restart or a 502 from
        the ingress, which is exactly the transient case the backoff exists
        for. 404 is the only status that cannot fix itself, because it is what
        a room that is gone answers.
        """
        from istota.transport.talk.supervisor import RoomWatcher

        client = _client()
        client.join_room_session = AsyncMock(side_effect=_http_error(500))
        sup, ws = await _armed_supervisor(
            config, client, [_WELCOME, _HELLO_OK, _ROOM_OK],
        )
        watcher = RoomWatcher(sup, "grp")

        with pytest.raises(httpx.HTTPStatusError):
            await watcher._session()
        assert sup.stats().get("departed_rooms", 0) == 0


class TestAFailedSettingsFetchIsSharedTheWayAGoodOneIs:
    """ISSUE-416, defect 1: the lock collapsed a burst only on the happy path.

    `settings()` held `_settings_lock` across the fetch but stamped
    `_settings_at` only on success, so every waiter released into a failed
    cache issued its own serial fetch — N watchers, N sequential 15s timeouts
    against an endpoint that was already refusing. That is the opposite of what
    the lock is there for, on the path where it matters most: it was the
    amplifier that turned ISSUE-414's one throttled endpoint into N serial
    waits on it.
    """

    @pytest.mark.asyncio
    async def test_twenty_waiters_on_a_failing_fetch_make_one_call(
        self, config,
    ):
        client = _client()
        client.get_signaling_settings = AsyncMock(
            side_effect=_http_error(429),
        )
        sup = _supervisor(config, client)

        results = await asyncio.gather(
            *[sup.settings() for _ in range(20)], return_exceptions=True,
        )

        assert client.get_signaling_settings.await_count == 1
        assert all(isinstance(r, Exception) for r in results)
        assert sup.stats()["settings_failures"] == 1
        assert sup.stats()["settings_failures_shared"] == 19

    @pytest.mark.asyncio
    async def test_a_shared_refusal_carries_the_original_as_its_cause(
        self, config,
    ):
        """A fresh exception, never the stored instance.

        Re-raising one object from several coroutines accumulates their
        tracebacks onto it, and the line a watcher logs is
        `type(e).__name__: e` — which would then name whichever coroutine got
        there first rather than the failure.
        """
        client = _client()
        original = _http_error(429)
        client.get_signaling_settings = AsyncMock(side_effect=original)
        sup = _supervisor(config, client)

        with pytest.raises(Exception):
            await sup.settings()
        with pytest.raises(RuntimeError) as caught:
            await sup.settings()

        assert caught.value is not original
        assert caught.value.__cause__ is original
        assert "not being retried yet" in str(caught.value)

    @pytest.mark.asyncio
    async def test_the_window_expires_so_a_recovery_is_not_held_back(
        self, config,
    ):
        """The negative window collapses a burst; it must not delay a fix."""
        from istota.transport.talk import supervisor as sup_mod

        client = _client()
        client.get_signaling_settings = AsyncMock(
            side_effect=_http_error(429),
        )
        sup = _supervisor(config, client)
        with pytest.raises(Exception):
            await sup.settings()

        sup._settings_error_at = (
            time.monotonic() - sup_mod._SETTINGS_FAILURE_TTL_SECONDS - 1
        )
        client.get_signaling_settings = AsyncMock(return_value={
            "server": "https://hpb.test/standalone-signaling",
            "signalingMode": "external",
            "helloAuthParams": {"2.0": {"token": "jwt"}},
        })

        settings = await sup.settings()
        assert settings.server == "https://hpb.test/standalone-signaling"
        # …and a later failure is not answered out of the cleared cache.
        assert sup._settings_error is None

    @pytest.mark.asyncio
    async def test_a_cancelled_fetch_is_not_cached_as_a_shared_failure(
        self, config,
    ):
        """Shutdown says nothing about the server.

        Caching a `CancelledError` would refuse every other watcher over an
        event that has nothing to do with them, and `AsyncRuntime.stop` cancels
        in-flight work by design.
        """
        client = _client()
        client.get_signaling_settings = AsyncMock(
            side_effect=asyncio.CancelledError(),
        )
        sup = _supervisor(config, client)

        with pytest.raises(asyncio.CancelledError):
            await sup.settings()

        assert sup._settings_error is None
        assert sup.stats().get("settings_failures", 0) == 0


class TestAWatcherThatNeverConnectsEscalates:
    """ISSUE-416, defect 2: wedged and flapping were the same state.

    `_start_missing` skips any token whose task is not `done()`, which is right
    for a watcher between reconnects and wrong for one that has never reached a
    socket — and nothing distinguished them. That is why ISSUE-414 was
    invisible from outside: the supervisor reported watchers present, the
    reconciler was healthy, `doctor` saw a socket count that added up, and one
    room was simply dark.
    """

    async def _one_watched_room(self, config, client):
        sup = _supervisor(config, client)
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "grp", 10)
        await sup.reconcile()
        return sup

    @pytest.mark.asyncio
    async def test_a_young_watcher_that_has_not_connected_is_left_alone(
        self, config,
    ):
        """The cost of being wrong here is cancelling one that was about to
        work, so the threshold is generous and this is what holds it."""
        client = _client([
            {"token": "grp", "type": 2, "lastMessage": {"id": 10}},
        ])
        sup = await self._one_watched_room(config, client)
        task = sup._tasks["grp"]

        await sup.reconcile()

        assert sup._tasks["grp"] is task
        assert sup.stats().get("watchers_never_connected", 0) == 0
        assert sup.stats()["never_connected"] == []

        await sup._stop_watcher("grp")

    @pytest.mark.asyncio
    async def test_a_watcher_past_the_deadline_is_cancelled_and_replaced(
        self, config,
    ):
        from istota.transport.talk import supervisor as sup_mod

        client = _client([
            {"token": "grp", "type": 2, "lastMessage": {"id": 10}},
        ])
        sup = await self._one_watched_room(config, client)
        first = sup._tasks["grp"]
        sup._watchers["grp"].started_at = (
            time.monotonic() - sup_mod._NEVER_CONNECTED_SECONDS - 1
        )

        await sup.reconcile()

        # Cancelled, awaited, and replaced by a fresh watcher in the same pass:
        # a watcher stuck on an await that never returns cannot recover on its
        # own, because its backoff loop is inside the task.
        assert first.done()
        assert sup._tasks["grp"] is not first
        assert sup.stats()["watchers_never_connected"] == 1
        assert sup.stats()["never_connected"] == ["grp"]

        await sup._stop_watcher("grp")

    @pytest.mark.asyncio
    async def test_a_watcher_that_has_connected_once_is_never_swept(
        self, config,
    ):
        """`ever_connected`, not `connected`.

        A watcher mid-reconnect has `connected == False` and an arbitrarily old
        `started_at`, so a sweep reading the moment rather than the history
        would cancel healthy watchers on every pass — trading a blind spot for
        churn.
        """
        from istota.transport.talk import supervisor as sup_mod

        client = _client([
            {"token": "grp", "type": 2, "lastMessage": {"id": 10}},
        ])
        sup = await self._one_watched_room(config, client)
        task = sup._tasks["grp"]
        watcher = sup._watchers["grp"]
        watcher.ever_connected = True
        watcher.connected = False
        watcher.started_at = (
            time.monotonic() - sup_mod._NEVER_CONNECTED_SECONDS - 1
        )

        await sup.reconcile()

        assert sup._tasks["grp"] is task
        assert sup.stats().get("watchers_never_connected", 0) == 0

        await sup._stop_watcher("grp")

    @pytest.mark.asyncio
    async def test_a_room_that_connects_later_clears_its_mark(self, config):
        client = _client([
            {"token": "grp", "type": 2, "lastMessage": {"id": 10}},
        ])
        sup = await self._one_watched_room(config, client)
        sup._never_connected["grp"] = 2

        sup._watchers["grp"].ever_connected = True
        await sup.reconcile()

        assert sup.stats()["never_connected"] == []

        await sup._stop_watcher("grp")

    @pytest.mark.asyncio
    async def test_doctor_reports_it_apart_from_a_reconnecting_watcher(
        self, config,
    ):
        """The distinguishing assertion: `disconnected` is a moment and this is
        a history, so a check that folded them would say the same thing about a
        healthy watcher between reconnects."""
        client = _client([
            {"token": "grp", "type": 2, "lastMessage": {"id": 10}},
        ])
        sup = await self._one_watched_room(config, client)
        for watcher in sup._watchers.values():
            watcher.connected = True
        sup._never_connected["grp"] = 1

        sig.set_stats_source(sup.stats)
        try:
            result = doctor.check_signaling_watchers(config, probe=False)
            assert result.status == doctor.WARN
            assert "never connected" in result.detail
            assert "disconnected:" not in result.detail
        finally:
            sig.clear_stats_source()
            await sup._stop_watcher("grp")


class TestPayloadDirectIsDecidedByTheSupervisor:
    """Stage 5's safety rule lives in `mark_dirty`, not in the watcher.

    A watcher offers what the relay carried; the supervisor decides whether it
    can be used, because that depends on what else landed in the same burst.
    """

    def _config(self, config, *, payload_direct):
        config.talk.signaling.payload_direct = payload_direct
        return config

    async def _armed(self, config):
        client = _client([
            {"token": "grp", "type": 2, "lastMessage": {"id": 10}},
        ])
        sup = _supervisor(config, client)
        sup._live = {"grp"}
        sup._watchable = {"grp"}
        sup._context = {
            "grp": poller.RoomContext(conv_type=2, display_name="team"),
        }
        return sup

    @pytest.mark.asyncio
    async def test_a_comment_is_queued_when_payload_direct_is_on(self, config):
        sup = await self._armed(self._config(config, payload_direct=True))

        sup.mark_dirty("grp", watcher_token="grp", comments=[{"id": 11}])

        assert sup._pending["grp"] == [{"id": 11}]
        assert "grp" not in sup._force_fetch

    @pytest.mark.asyncio
    async def test_a_comment_is_ignored_when_payload_direct_is_off(
        self, config,
    ):
        """The default. Trigger mode must be untouched by this stage."""
        sup = await self._armed(self._config(config, payload_direct=False))

        sup.mark_dirty("grp", watcher_token="grp", comments=[{"id": 11}])

        assert sup._pending == {}
        assert "grp" in sup._force_fetch

    @pytest.mark.asyncio
    async def test_a_refresh_in_the_same_burst_forces_a_fetch(self, config):
        """The rule the whole stage rests on.

        Talk sends a bare refresh for a message with no visible rendering and
        for a system message outside the relay set, so a payload-less event
        means there is a message only a fetch can see. Ingesting the burst from
        payloads alone would advance the cursor past it and nothing would ever
        read it — the reconciliation `behind` comparison is a safety net
        measured in minutes, not a substitute.
        """
        sup = await self._armed(self._config(config, payload_direct=True))

        sup.mark_dirty("grp", watcher_token="grp", comments=[{"id": 11}])
        sup.mark_dirty("grp", watcher_token="grp", comments=None)

        assert "grp" in sup._force_fetch

        with patch(
            "istota.transport.talk.supervisor.ingest_relayed_comments",
            new=AsyncMock(return_value=[]),
        ) as direct, patch(
            "istota.transport.talk.supervisor.poll_one_conversation",
            new=AsyncMock(return_value=[]),
        ) as fetch:
            await sup._drain_once()

        assert direct.await_count == 0
        assert fetch.await_count == 1

    @pytest.mark.asyncio
    async def test_a_pure_payload_burst_makes_no_request(self, config):
        """The win: N messages, no `GET /chat` at all."""
        sup = await self._armed(self._config(config, payload_direct=True))

        sup.mark_dirty("grp", watcher_token="grp", comments=[{"id": 11}])
        sup.mark_dirty("grp", watcher_token="grp", comments=[{"id": 12}])

        with patch(
            "istota.transport.talk.supervisor.ingest_relayed_comments",
            new=AsyncMock(return_value=[]),
        ) as direct, patch(
            "istota.transport.talk.supervisor.poll_one_conversation",
            new=AsyncMock(return_value=[]),
        ) as fetch:
            await sup._drain_once()

        assert fetch.await_count == 0
        assert direct.await_count == 1
        assert direct.await_args.args[2] == [{"id": 11}, {"id": 12}]
        assert sup.stats()["payload_ingests"] == 1
        # Taken with the dirty bit. A payload outliving its drain would be
        # ingested against a cursor a later fetch had already advanced.
        assert sup._pending == {}

    @pytest.mark.asyncio
    async def test_a_failed_payload_ingest_retries_as_a_fetch(self, config):
        """The conservative half of the retry.

        The results block is one transaction, so a raise rolled the cursor back
        with it and a fetch from that cursor reads everything the batch held
        plus anything the relay did not carry. Replaying the batch would retry
        exactly the input that just failed and would still not see the rest.
        """
        sup = await self._armed(self._config(config, payload_direct=True))
        sup.mark_dirty("grp", watcher_token="grp", comments=[{"id": 11}])

        with patch(
            "istota.transport.talk.supervisor.ingest_relayed_comments",
            new=AsyncMock(side_effect=RuntimeError("results transaction failed")),
        ):
            await sup._drain_once()

        assert sup.stats()["fetch_failures"] == 1
        assert "grp" in sup._dirty
        assert "grp" in sup._force_fetch
        assert sup._pending == {}

        with patch(
            "istota.transport.talk.supervisor.ingest_relayed_comments",
            new=AsyncMock(return_value=[]),
        ) as direct, patch(
            "istota.transport.talk.supervisor.poll_one_conversation",
            new=AsyncMock(return_value=[]),
        ) as fetch:
            await sup._drain_once()

        assert direct.await_count == 0
        assert fetch.await_count == 1

    @pytest.mark.asyncio
    async def test_a_departed_room_drops_its_queued_payload(self, config):
        sup = await self._armed(self._config(config, payload_direct=True))
        sup.mark_dirty("grp", watcher_token="grp", comments=[{"id": 11}])

        sup._watchable = set()
        await sup._stop_departed()

        assert sup._pending == {}
        assert sup._force_fetch == set()


def _comment(msg_id):
    return {
        "id": msg_id,
        "actorId": "alice",
        "actorType": "users",
        "message": f"message {msg_id}",
        "messageType": "comment",
        "messageParameters": {},
        "timestamp": 1700000000,
    }


class TestAFailedCatchUpLeavesTheRoomOwedAFetch:
    """ISSUE-1066: a failed catch-up, then one relayed payload, skipped the gap.

    `ingest_relayed_comments` keeps `id > cursor` and advances the cursor to the
    highest it ingested; it cannot tell that the batch does not start right
    after the cursor, because Talk ids are not dense. So a reconnect whose
    catch-up fetch failed has to leave the room needing a fetch, or the next
    payload moves the cursor past whatever was posted while the watcher was
    down, and the reconciliation's `lastMessage.id` comparison then reads the
    room as up to date.
    """

    async def _armed(self, config, client):
        config.talk.signaling.payload_direct = True
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "grp", 100)
        sup = _supervisor(config, client)
        sup._live = {"grp"}
        sup._watchable = {"grp"}
        sup._context = {
            "grp": poller.RoomContext(conv_type=2, display_name="team"),
        }
        return sup

    @staticmethod
    def _cursor_and_cached(config):
        with db.get_db(config.db_path) as conn:
            cursor = db.get_talk_poll_state(conn, "grp")
            cached = {
                row[0] for row in conn.execute(
                    "SELECT message_id FROM talk_messages "
                    "WHERE conversation_token = 'grp'"
                )
            }
        return cursor, cached

    @pytest.mark.asyncio
    async def test_the_next_payload_does_not_strand_the_gap(self, config):
        client = _client()
        client.fetch_messages_since = AsyncMock(side_effect=[
            RuntimeError("502"), [_comment(101), _comment(102)],
        ])
        sup = await self._armed(config, client)

        await sup.catch_up("grp")
        sup.mark_dirty("grp", watcher_token="grp", comments=[_comment(102)])
        await sup._drain_once()

        cursor, cached = self._cursor_and_cached(config)
        assert 101 in cached, (cursor, cached)
        assert cursor == 102
        assert sup.stats()["fetches"] == 1
        assert sup.stats().get("payload_ingests", 0) == 0

    @pytest.mark.asyncio
    async def test_a_gap_longer_than_fifty_is_read_whole(self, config):
        """The forced fetch is what reads the gap, so it must not stop at
        `poll_messages`' 50: the rest would sit above the cursor until the
        next relayed payload stepped over it."""
        gap = [_comment(i) for i in range(101, 181)]
        client = _client()
        client.fetch_messages_since = AsyncMock(side_effect=[
            RuntimeError("502"), gap + [_comment(181)],
        ])
        client.poll_messages = AsyncMock(return_value=gap[:50])
        sup = await self._armed(config, client)

        await sup.catch_up("grp")
        sup.mark_dirty("grp", watcher_token="grp", comments=[_comment(181)])
        await sup._drain_once()
        sup.mark_dirty("grp", watcher_token="grp", comments=[_comment(182)])
        await sup._drain_once()

        cursor, cached = self._cursor_and_cached(config)
        assert set(range(101, 183)) <= cached, sorted(set(range(101, 183)) - cached)
        assert cursor == 182

    @pytest.mark.asyncio
    async def test_a_page_talk_returned_short_does_not_strand_the_gap(self, config):
        """ISSUE-1235: Talk drops a hidden comment from a window it read whole,
        so the catch-up's first page came back short and the read stopped; the
        next relayed payload then moved the cursor past the rest."""
        from tests.support.talk_chat_paging import client_over

        client = client_over(config, list(range(101, 501)), hidden={150})
        client.get_participants = AsyncMock(return_value=[
            {"actorId": "alice", "actorType": "users", "displayName": "Alice"},
            {"actorId": "istota", "actorType": "users", "displayName": "Istota"},
        ])
        client.send_message = AsyncMock(return_value={"id": 9999})
        sup = await self._armed(config, client)

        await sup.catch_up("grp")
        sup.mark_dirty("grp", watcher_token="grp", comments=[_comment(501)])
        await sup._drain_once()

        cursor, cached = self._cursor_and_cached(config)
        expected = set(range(101, 502)) - {150}
        assert expected <= cached, sorted(expected - cached)[:5]
        assert cursor == 501

    @pytest.mark.asyncio
    async def test_a_failed_catch_up_does_not_wake_the_drain(self, config):
        """Owed a fetch, not handed a hot retry against a server that just
        failed: the bit waits for the next event or reconciliation, the way a
        failed drain's does."""
        client = _client()
        client.fetch_messages_since = AsyncMock(side_effect=RuntimeError("502"))
        sup = await self._armed(config, client)

        await sup.catch_up("grp")

        assert "grp" in sup._dirty
        assert "grp" in sup._force_fetch
        assert not sup._wake.is_set()
        assert sup.stats()["catch_up_failures"] == 1

    @pytest.mark.asyncio
    async def test_a_room_marked_during_a_good_catch_up_wakes_the_drain(
        self, config,
    ):
        """A reconciliation can mark the room while the catch-up holds its
        flag. The drain skips the room and spends the wake doing it, so
        without a fresh one the mark waits for an unrelated event or the next
        reconciliation."""
        client = _client()
        sup = await self._armed(config, client)
        calls = []

        async def fetch_since(token, since_id, **_kw):
            calls.append(since_id)
            if len(calls) == 1:
                sup.mark_dirty(token)
                await sup._drain_once()
                sup._wake.clear()
                return [_comment(101)]
            return [_comment(102)]

        client.fetch_messages_since = AsyncMock(side_effect=fetch_since)

        await sup.catch_up("grp")

        assert sup._wake.is_set()
        await sup._drain_once()
        assert calls == [100, 101]
        cursor, cached = self._cursor_and_cached(config)
        assert cached == {101, 102}
        assert cursor == 102

    @pytest.mark.asyncio
    async def test_the_next_reconciliation_retries_it(self, config):
        """The room need not read as behind: nothing may have been posted
        during the gap. It is still owed its fetch, and without a wake it
        would wait for an event in some room and count as `stale_dirty`."""
        config.talk.signaling.payload_direct = True
        client = _client([
            {"token": "grp", "type": 2, "displayName": "team",
             "lastMessage": {"id": 100}},
        ])
        client.fetch_messages_since = AsyncMock(side_effect=[
            RuntimeError("502"), [],
        ])
        sup = _supervisor(config, client)
        with db.get_db(config.db_path) as conn:
            db.set_talk_poll_state(conn, "grp", 100)
        await sup.reconcile()
        sup._dirty.clear()
        sup._force_fetch.clear()

        await sup.catch_up("grp")
        sup._wake.clear()
        await sup.reconcile()

        assert sup._wake.is_set()
        await sup._drain_once()
        assert sup.stats()["fetches"] == 1
        assert "grp" not in sup._dirty

        await sup._stop_watcher("grp")
