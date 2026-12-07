"""A paired Baileys session that stays closed is an outage somebody hears about (#1008).

On 2026-12-01 WhatsApp refused the client version Baileys 7.0.0-rc14
advertised, every connection closed with 405 for about 21 hours, and nothing
alerted: the sidecar's link to the daemon stayed up, `ready` stayed true, and
doctor answered OK. Once the sidecar reported the 405 as a transient `fatal`,
`ready` cleared, but a transient fatal is only logged and doctor's not-ready
arm is a WARN, so the hourly sweep still paged nobody.

The bridge now keeps the time since the session was last open. Past
`session_down_alert_seconds` on a paired session it calls `on_session_down`
once per outage, and doctor FAILs. An unpaired install, a pairing window, a
permanent fault and a latched replaced connection each have their own alert
or their own WARN and are left to it. The sidecar's half (it reports every
transient close, with how long the session has been down, and backs off) is
`tests/test_whatsapp_sidecar_vendoring.py::TestAClosedSessionIsReported`.
"""

from __future__ import annotations

import asyncio

import pytest

from istota import db, doctor
from istota.transport.whatsapp import baileys_bridge, baileys_runtime

from .test_whatsapp_baileys_doctor import _Status, _run as _doctor_run
from .test_whatsapp_baileys_runtime import USER, _config

THRESHOLD = 900.0


@pytest.fixture(autouse=True)
def _no_leaked_bridge():
    yield
    baileys_bridge.clear_active_bridge()


def _bridge(tmp_path):
    """A bridge whose session is open."""
    downs = []
    bridge = baileys_bridge.BaileysBridge(
        _config(tmp_path),
        session_down_alert_seconds=THRESHOLD,
        on_session_down=lambda seconds, reason: downs.append((seconds, reason)),
    )
    # A fatal frame only ever arrives on a connected link.
    bridge._status.connected = True
    bridge._dispatch("ready", {})
    return bridge, downs


def _fatal(bridge, reason, *, now, permanent=False, **fields):
    bridge._handle_fatal(
        {"reason": reason, "permanent": permanent, **fields}, now=now,
    )


class TestTheBridgeTimesTheOutage:
    def test_a_run_of_refusals_alerts_once_past_the_threshold(self, tmp_path):
        bridge, downs = _bridge(tmp_path)

        for step in range(0, 1200, 30):
            _fatal(bridge, "client_refused", now=2000.0 + step)
            bridge.check_session_down(now=2000.0 + step)

        assert downs == [(int(THRESHOLD), "client_refused")]
        assert bridge.status.ready is False

    def test_nothing_is_said_before_the_threshold(self, tmp_path):
        bridge, downs = _bridge(tmp_path)

        _fatal(bridge, "client_refused", now=2000.0)
        bridge.check_session_down(now=2000.0 + THRESHOLD - 1)

        assert downs == []

    def test_any_transient_close_counts_not_only_a_refusal(self, tmp_path):
        """Item 3 of the issue: 428, 503 and 408 reconnected with no frame at
        all, so a day of them was as silent as the 405s were."""
        bridge, downs = _bridge(tmp_path)

        _fatal(bridge, "disconnected", now=2000.0, status=428)
        bridge.check_session_down(now=2000.0 + THRESHOLD)

        assert downs == [(int(THRESHOLD), "disconnected")]

    def test_the_sidecars_down_time_dates_a_run_this_process_joined_late(
        self, tmp_path,
    ):
        """A scheduler restarted mid-outage hears of it from the sidecar's
        re-announced frame, which says how long the session has been down."""
        bridge, downs = _bridge(tmp_path)

        _fatal(
            bridge, "client_refused", now=5000.0,
            down_ms=int((THRESHOLD + 60) * 1000),
        )
        bridge.check_session_down(now=5000.0)

        assert downs == [(int(THRESHOLD + 60), "client_refused")]

    def test_an_unreadable_down_time_is_ignored(self, tmp_path):
        bridge, downs = _bridge(tmp_path)

        for bad in (-5, "3600000", True, 10**15):
            _fatal(bridge, "client_refused", now=5000.0, down_ms=bad)
        bridge.check_session_down(now=5000.0 + 1)

        assert downs == []

    def test_a_lost_link_counts_as_down(self, tmp_path):
        """No sidecar connected for fifteen minutes is the same outage from
        the user's side, whatever stopped it."""
        bridge, downs = _bridge(tmp_path)

        bridge._close_link("link lost", now=2000.0)
        bridge.check_session_down(now=2000.0 + THRESHOLD)

        assert downs == [(int(THRESHOLD), "no_sidecar")]

    def test_a_ready_ends_the_outage_and_the_next_one_alerts_again(self, tmp_path):
        bridge, downs = _bridge(tmp_path)
        _fatal(bridge, "client_refused", now=2000.0)
        bridge.check_session_down(now=2000.0 + THRESHOLD)

        bridge._dispatch("ready", {})
        bridge.check_session_down(now=9000.0)
        _fatal(bridge, "disconnected", now=10_000.0)
        bridge.check_session_down(now=10_000.0 + THRESHOLD)

        assert [reason for _, reason in downs] == ["client_refused", "disconnected"]

    def test_a_bridge_that_never_saw_the_session_open_counts_from_its_start(
        self, tmp_path,
    ):
        """A paired session whose sidecar never reaches `open` after a
        restart: no frame need ever arrive for this to be an outage."""
        downs = []
        bridge = baileys_bridge.BaileysBridge(
            _config(tmp_path),
            session_down_alert_seconds=THRESHOLD,
            on_session_down=lambda seconds, reason: downs.append((seconds, reason)),
        )
        bridge._session_down_since = 100.0

        bridge.check_session_down(now=100.0 + THRESHOLD)

        assert downs == [(int(THRESHOLD), "no_sidecar")]


class TestWhatIsNotThisOutage:
    def test_an_unpaired_session_is_waiting_for_a_scan(self, tmp_path):
        bridge, downs = _bridge(tmp_path)
        _fatal(bridge, "client_refused", now=2000.0)
        bridge._session_unpaired = True

        bridge.check_session_down(now=2000.0 + 10 * THRESHOLD)

        assert downs == []
        assert bridge.status.session_down is False

    def test_a_permanent_fault_has_its_own_alert(self, tmp_path):
        fatals = []
        bridge, downs = _bridge(tmp_path)
        bridge._on_fatal = fatals.append

        _fatal(bridge, "logged_out", now=2000.0, permanent=True)
        bridge.check_session_down(now=2000.0 + 10 * THRESHOLD)

        assert fatals == ["logged_out"]
        assert downs == []

    def test_a_latched_replaced_connection_has_its_own_alert(self, tmp_path):
        bridge, downs = _bridge(tmp_path)

        bridge._handle_fatal({
            "reason": "connection_replaced", "permanent": False,
            "replacements": 5, "latched": True, "announce": 0,
        }, now=2000.0)
        bridge.check_session_down(now=2000.0 + 10 * THRESHOLD)

        assert downs == []

    def test_an_open_pairing_window_is_the_operator_at_work(self, tmp_path):
        """A re-pair restarts the socket (515 after a scan, 408 at the end of
        a code run), and each close is reported as `disconnected`."""
        bridge, downs = _bridge(tmp_path)
        bridge._pairing_window = object()
        _fatal(bridge, "disconnected", now=2000.0, status=515)

        bridge.check_session_down(now=2000.0 + 10 * THRESHOLD)

        assert downs == []
        assert bridge._session_down_for(2000.0 + 10 * THRESHOLD) is None

    def test_a_stopping_bridge_says_nothing(self, tmp_path):
        bridge, downs = _bridge(tmp_path)
        _fatal(bridge, "client_refused", now=2000.0)
        bridge._stopping = True

        bridge.check_session_down(now=2000.0 + THRESHOLD)

        assert downs == []


class TestTheRecovery:
    def test_an_open_after_an_alert_says_so_once(self, tmp_path):
        ups = []
        bridge, downs = _bridge(tmp_path)
        bridge._on_session_up = lambda: ups.append(1)
        _fatal(bridge, "client_refused", now=2000.0)
        bridge.check_session_down(now=2000.0 + THRESHOLD)

        bridge._dispatch("ready", {})
        bridge._dispatch("ready", {})

        assert len(downs) == 1
        assert ups == [1]

    def test_a_short_blip_closes_nothing(self, tmp_path):
        ups = []
        bridge, _ = _bridge(tmp_path)
        bridge._on_session_up = lambda: ups.append(1)
        _fatal(bridge, "disconnected", now=2000.0)

        bridge._dispatch("ready", {})

        assert ups == []

    async def test_the_open_row_is_closed_so_the_next_outage_is_pushed(
        self, tmp_path, monkeypatch,
    ):
        """An open row is bumped, not delivered, so an outage that ended on
        its own would otherwise silence the next one."""
        config = _config(tmp_path)
        pushed = []
        monkeypatch.setattr(
            baileys_runtime, "_push_baileys_alert",
            lambda cfg, raised: pushed.append(raised),
        )

        await baileys_runtime._announce_session_down(config, 900, "client_refused")
        await baileys_runtime._close_session_down(config)
        with db.get_db(config.db_path) as conn:
            closed = [r[0] for r in conn.execute("SELECT state FROM notifications")]
        await baileys_runtime._announce_session_down(config, 900, "disconnected")

        assert closed == ["resolved"]
        # A closed row is reopened and delivered; an open one would be bumped.
        assert [r.deliver for r in pushed] == [True, True]


class TestTheStatusSaysSo:
    def test_the_status_carries_the_outage_and_its_length(
        self, tmp_path, monkeypatch,
    ):
        bridge, _ = _bridge(tmp_path)
        _fatal(bridge, "client_refused", now=2000.0)
        monkeypatch.setattr(
            bridge, "_monotonic", lambda: 2000.0 + THRESHOLD + 30,
        )

        status = bridge.status

        assert status.session_down is True
        assert status.session_down_seconds == int(THRESHOLD + 30)

    def test_an_open_session_reports_no_outage(self, tmp_path):
        bridge, _ = _bridge(tmp_path)

        status = bridge.status

        assert status.session_down is False
        assert status.session_down_seconds is None

    def test_a_transient_fault_is_logged_once_a_run(self, tmp_path, caplog):
        """A 3 s reconnect used to write one ERROR line per attempt."""
        bridge, _ = _bridge(tmp_path)

        with caplog.at_level("DEBUG", logger=baileys_bridge.logger.name):
            for step in range(5):
                _fatal(bridge, "client_refused", now=2000.0 + step)

        errors = [r for r in caplog.records if r.levelname == "ERROR"]
        assert len(errors) == 1

    def test_a_routine_reconnect_warns_once_a_run_with_its_status(
        self, tmp_path, caplog,
    ):
        """#1116: a close that reconnects in seconds is not a fault."""
        bridge, _ = _bridge(tmp_path)

        with caplog.at_level("DEBUG", logger=baileys_bridge.logger.name):
            for step in range(3):
                _fatal(bridge, "disconnected", now=2000.0 + step, status=428)

        fatal = [r for r in caplog.records if "baileys.fatal" in r.getMessage()]
        assert [r.levelname for r in fatal] == ["WARNING", "DEBUG", "DEBUG"]
        assert "reason=disconnected status=428 permanent=False" in (
            fatal[0].getMessage()
        )

    @pytest.mark.parametrize("status", [None, "428", True, 0, -1])
    def test_a_missing_or_odd_status_logs_unknown(
        self, tmp_path, caplog, status,
    ):
        bridge, _ = _bridge(tmp_path)
        fields = {} if status is None else {"status": status}

        with caplog.at_level("DEBUG", logger=baileys_bridge.logger.name):
            _fatal(bridge, "disconnected", now=2000.0, **fields)

        (record,) = [
            r for r in caplog.records if "baileys.fatal" in r.getMessage()
        ]
        assert "status=unknown" in record.getMessage()

    def test_a_permanent_fault_still_logs_error(self, tmp_path, caplog):
        bridge, _ = _bridge(tmp_path)

        with caplog.at_level("DEBUG", logger=baileys_bridge.logger.name):
            _fatal(bridge, "logged_out", now=2000.0, permanent=True, status=401)

        (record,) = [
            r for r in caplog.records if "baileys.fatal" in r.getMessage()
        ]
        assert record.levelname == "ERROR"
        assert "status=401" in record.getMessage()


class TestDoctorFails:
    def test_a_paired_session_down_past_the_threshold_fails(self, tmp_path):
        baileys_bridge.set_active_bridge(_Status(
            listening=True, connected=True, ready=False,
            session_down=True, session_down_seconds=1800,
        ))

        result = _doctor_run(_config(tmp_path), "whatsapp.baileys_bridge")

        assert result.status == doctor.FAIL
        assert "30 minutes" in result.detail
        assert "sidecar.log" in result.remedy

    def test_it_fails_with_no_sidecar_connected_too(self, tmp_path):
        baileys_bridge.set_active_bridge(_Status(
            listening=True, connected=False, ready=False,
            session_down=True, session_down_seconds=3600,
        ))

        result = _doctor_run(_config(tmp_path), "whatsapp.baileys_bridge")

        assert result.status == doctor.FAIL

    def test_a_short_reconnect_still_warns(self, tmp_path):
        baileys_bridge.set_active_bridge(_Status(
            listening=True, connected=True, ready=False,
            session_down=False, session_down_seconds=60,
        ))

        result = _doctor_run(_config(tmp_path), "whatsapp.baileys_bridge")

        assert result.status == doctor.WARN


class TestTheAlert:
    async def test_it_is_one_row_under_its_own_key_and_is_pushed_once(
        self, tmp_path, monkeypatch,
    ):
        config = _config(tmp_path)
        pushed = []
        monkeypatch.setattr(
            baileys_runtime, "_push_baileys_alert",
            lambda cfg, raised: pushed.append(raised),
        )

        await baileys_runtime._announce_session_down(config, 900, "client_refused")
        await baileys_runtime._announce_session_down(config, 1800, "client_refused")

        with db.get_db(config.db_path) as conn:
            rows = conn.execute(
                "SELECT user_id, dedup_key FROM notifications"
            ).fetchall()
        assert [tuple(r) for r in rows] == [(USER, "whatsapp:baileys-session-down")]
        assert [r.deliver for r in pushed] == [True, False]

    def test_a_refused_client_is_told_to_update(self):
        body = baileys_runtime._session_down_alert_body(1800, "client_refused")

        assert "30 minutes" in body
        assert "istota-stack update" in body
        assert "pair --reset" not in body

    def test_another_cause_points_at_the_sidecar_log(self):
        body = baileys_runtime._session_down_alert_body(900, "disconnected")

        assert "sidecar.log" in body
        assert "pair --reset" not in body

    def test_a_reason_from_the_sidecar_is_bounded(self):
        body = baileys_runtime._session_down_alert_body(900, "x" * 500 + "@s.whatsapp.net")

        assert "@s.whatsapp.net" not in body

    def test_the_bridge_is_started_with_the_callback(self, tmp_path, monkeypatch):
        seen = {}

        class _Bridge:
            def __init__(self, config, **kwargs):
                seen.update(kwargs)

            async def start(self):
                return None

            async def stop(self):
                return None

        monkeypatch.setattr(baileys_bridge, "BaileysBridge", _Bridge)
        monkeypatch.setattr(
            baileys_bridge, "resolve_sidecar_argv", lambda config: (),
        )
        monkeypatch.setattr(
            "istota.async_runtime.run_coro", lambda coro, **kw: asyncio.run(coro),
        )
        monkeypatch.setattr(
            "istota.async_runtime.get_async_runtime",
            lambda: type("_RT", (), {"add_cleanup_hook": staticmethod(lambda f: None)})(),
        )

        assert baileys_runtime.start_baileys_bridge(_config(tmp_path)) is True
        assert callable(seen.get("on_session_down"))
        assert callable(seen.get("on_session_up"))


class TestTheWatcherRuns:
    async def test_the_watcher_calls_the_check_on_its_interval(
        self, tmp_path, monkeypatch,
    ):
        bridge, _ = _bridge(tmp_path)
        calls = []
        monkeypatch.setattr(bridge, "check_session_down", lambda: calls.append(1))
        monkeypatch.setattr(baileys_bridge, "SESSION_DOWN_CHECK_SECONDS", 0.01)

        task = asyncio.ensure_future(bridge._watch_session_down())
        await asyncio.sleep(0.05)
        task.cancel()

        assert len(calls) >= 2
