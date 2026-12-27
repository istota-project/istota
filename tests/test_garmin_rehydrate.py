"""What a failed Garmin token rehydrate means (ISSUE-1014).

`Garmin().login(tokenstore=...)` loads the stored tokens, then fetches the
social profile and settings (three tries each) and turns any failure there
into `GarminConnectAuthenticationError`, chained to the real cause. Only a
401 says the tokens are dead. A network error, a 5xx or a 429 used to be read
the same way, and the caller wiped the connection.
"""

from __future__ import annotations

import json

import pytest
import requests
from garminconnect import (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)

from istota import db as framework_db
from istota.health import garmin as gm
from tests.support.sleep_spy import sleep_spy

_TOKENSTORE = "x" * 600


@pytest.fixture(autouse=True)
def _secret_key(monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "test-key-test-key-test-key-test-key-test-key")


@pytest.fixture(autouse=True)
def _reset_factory():
    gm.set_adapter_factory(None)
    yield
    gm.set_adapter_factory(None)


@pytest.fixture
def fdb(tmp_path):
    path = tmp_path / "istota.db"
    framework_db.init_db(path)
    return path


def _profile_failure(root: BaseException) -> GarminConnectAuthenticationError:
    """The exception `login` raises when the profile fetch keeps failing."""
    try:
        try:
            raise root
        except BaseException as e:
            raise GarminConnectAuthenticationError(
                "Failed to retrieve social profile"
            ) from e
    except GarminConnectAuthenticationError as wrapped:
        return wrapped


def _adapter_whose_login_raises(exc: BaseException) -> gm._RealGarminAdapter:
    class _Garmin:
        def login(self, tokenstore=None):
            raise exc

    class _Sdk:
        Garmin = _Garmin

    adapter = gm._RealGarminAdapter.__new__(gm._RealGarminAdapter)
    adapter._sdk = _Sdk()
    adapter._client = None
    adapter._mfa_state = None
    return adapter


def _load(exc: BaseException) -> None:
    _adapter_whose_login_raises(exc).load_tokens({"tokenstore": _TOKENSTORE})


class TestWhatAFailedRehydrateMeans:
    @pytest.mark.parametrize("root", [
        GarminConnectConnectionError("API Error 401 - "),
        GarminConnectConnectionError("API Error 401 - Unauthorized"),
    ])
    def test_a_401_means_the_tokens_are_dead(self, root):
        with pytest.raises(gm.GarminAuthError):
            _load(_profile_failure(root))

    def test_tokens_that_did_not_load_are_dead(self):
        """`loads` failed, so `login` fell through to a credential login."""
        with pytest.raises(gm.GarminAuthError):
            _load(GarminConnectAuthenticationError("Username and password are required"))

    @pytest.mark.parametrize("root", [
        requests.exceptions.ConnectionError("Max retries exceeded with url"),
        requests.exceptions.ReadTimeout("Read timed out. (read timeout=15)"),
        GarminConnectConnectionError("API Error 503 - Service Unavailable"),
        GarminConnectConnectionError("API Error 403 - "),
        json.JSONDecodeError("Expecting value", "<html>", 0),
    ])
    def test_garmin_out_of_reach_keeps_the_tokens(self, root):
        with pytest.raises(gm.GarminUnavailable):
            _load(_profile_failure(root))

    @pytest.mark.parametrize("exc", [
        _profile_failure(GarminConnectConnectionError("API Error 429 - ")),
        GarminConnectTooManyRequestsError("Too many login attempts."),
    ])
    def test_a_rate_limit_is_a_rate_limit(self, exc):
        with pytest.raises(gm.GarminRateLimited):
            _load(exc)

    def test_unavailable_is_not_an_auth_error(self):
        """Every caller that wipes on `GarminAuthError` must not catch this."""
        assert not issubclass(gm.GarminUnavailable, gm.GarminAuthError)


class TestTheTokensSurviveAnOutage:
    """Through `acquire_client` and the two jobs' callers, with the stored
    tokens and the reconnect notice as the witness."""

    def _store(self, fdb):
        gm.store_tokens(fdb, "alice", {"tokenstore": _TOKENSTORE}, email="user@example.com")

    def _raised(self, monkeypatch):
        from istota.notifications.resolvers import connected_service

        raised = []
        monkeypatch.setattr(
            connected_service, "raise_for_service", lambda *a, **k: raised.append(a),
        )
        monkeypatch.setattr(
            connected_service, "write_for_service", lambda *a, **k: raised.append(a),
        )
        return raised

    def test_the_health_sync_keeps_them(self, tmp_path, fdb, monkeypatch):
        from istota.health import garmin_sync
        from istota.health._migrate import ensure_initialised
        from istota.health.workspace import synthesize_health_context

        self._store(fdb)
        raised = self._raised(monkeypatch)
        gm.set_adapter_factory(lambda: _adapter_whose_login_raises(
            _profile_failure(requests.exceptions.ConnectionError("Max retries exceeded")),
        ))
        ctx = synthesize_health_context("alice", tmp_path / "workspace")
        ctx.ensure_dirs()
        ensure_initialised(ctx)

        result = garmin_sync.sync_garmin(ctx, fdb, days_back=1)

        assert not result.auth_error
        assert result.errors
        assert gm.load_tokens(fdb, "alice") is not None
        assert raised == []

    def test_the_health_sync_still_ends_dead_tokens(self, tmp_path, fdb, monkeypatch):
        from istota.health import garmin_sync
        from istota.health._migrate import ensure_initialised
        from istota.health.workspace import synthesize_health_context

        self._store(fdb)
        raised = self._raised(monkeypatch)
        gm.set_adapter_factory(lambda: _adapter_whose_login_raises(
            _profile_failure(GarminConnectConnectionError("API Error 401 - ")),
        ))
        ctx = synthesize_health_context("alice", tmp_path / "workspace")
        ctx.ensure_dirs()
        ensure_initialised(ctx)

        result = garmin_sync.sync_garmin(ctx, fdb, days_back=1)

        assert result.auth_error
        assert gm.load_tokens(fdb, "alice") is None
        assert len(raised) == 1

    def test_the_nightly_track_import_keeps_them(self, tmp_path, fdb, monkeypatch):
        from istota.config import Config, UserConfig
        from istota.scheduler import _run_garmin_track_import_inprocess

        self._store(fdb)
        raised = self._raised(monkeypatch)
        gm.set_adapter_factory(lambda: _adapter_whose_login_raises(
            _profile_failure(GarminConnectConnectionError("API Error 502 - Bad Gateway")),
        ))
        config = Config(
            db_path=fdb, temp_dir=tmp_path / "tmp", workspace_path=tmp_path / "ws",
            users={"alice": UserConfig()},
        )
        task = framework_db.Task(
            id=3, status="running", source_type="scheduled", user_id="alice",
            prompt="", skill="location",
            skill_args=json.dumps(["import-garmin-tracks"]),
            attempt_count=0, max_attempts=3,
        )

        ok, _ = _run_garmin_track_import_inprocess(task, config, ["import-garmin-tracks"])

        assert not ok
        assert gm.load_tokens(fdb, "alice") is not None
        assert raised == []


# ---------------------------------------------------------------------------
# Through the real SDK: only the HTTP layer is replaced, so a garminconnect
# release that changes how `login` wraps its errors turns these red.
# ---------------------------------------------------------------------------

import base64  # noqa: E402
import time  # noqa: E402


def _jwt(exp: float) -> str:
    def part(obj) -> str:
        raw = json.dumps(obj).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    return ".".join([
        part({"alg": "RS256"}),
        part({"exp": int(exp), "client_id": "c", "pad": "x" * 400}),
        "sig",
    ])


def _blob(*, expired: bool, refresh: str = "r1") -> str:
    exp = time.time() - 60 if expired else time.time() + 86400
    return json.dumps({"di_token": _jwt(exp), "di_refresh_token": refresh, "di_client_id": "c"})


class _Resp:
    def __init__(self, status: int, payload=None):
        self.status_code = status
        self.ok = 200 <= status < 300
        self._payload = payload if payload is not None else {}
        self.text = json.dumps(self._payload)
        self.content = self.text.encode()

    def json(self):
        return self._payload


@pytest.fixture
def real_sdk(monkeypatch):
    import garminconnect
    import garminconnect.client as gc_client

    sleep_spy(monkeypatch, garminconnect, record=False)
    state = {"refresh": None, "api": None, "refresh_calls": 0}

    def http_post(self, url, **kwargs):
        state["refresh_calls"] += 1
        outcome = state["refresh"]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def api_request(self, method, url, **kwargs):
        outcome = state["api"]
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome.ok and ("usersettings" in url.lower() or "user-settings" in url.lower()):
            return _Resp(200, {"userData": {"measurementSystem": "metric"}})
        return outcome

    monkeypatch.setattr(gc_client.Client, "_http_post", http_post)
    monkeypatch.setattr(requests.Session, "request", api_request)
    gm.set_adapter_factory(gm._RealGarminAdapter)
    return state


class TestThroughTheRealSdk:
    def _store(self, fdb, blob):
        gm.store_tokens(fdb, "alice", {"tokenstore": blob}, email="user@example.com")

    def test_a_refresh_that_cannot_reach_garmin_keeps_the_tokens(self, fdb, real_sdk):
        """The SDK's own login swallows this error and then reads the stale
        token's 401 as dead tokens; Cooper's trace on the first fix."""
        blob = _blob(expired=True)
        self._store(fdb, blob)
        real_sdk["refresh"] = requests.exceptions.ConnectionError("diauth unreachable")
        real_sdk["api"] = _Resp(401)
        with pytest.raises(gm.GarminUnavailable):
            gm.acquire_client(fdb, "alice")
        assert gm.load_tokens(fdb, "alice") == {"tokenstore": blob}

    def test_a_refresh_garmin_rejects_is_dead_tokens(self, fdb, real_sdk):
        self._store(fdb, _blob(expired=True))
        real_sdk["refresh"] = _Resp(400, {"error": "invalid_grant"})
        with pytest.raises(gm.GarminAuthError):
            gm.acquire_client(fdb, "alice")

    def test_a_fresh_token_garmin_answers_401_is_dead(self, fdb, real_sdk):
        self._store(fdb, _blob(expired=False))
        real_sdk["api"] = _Resp(401)
        with pytest.raises(gm.GarminAuthError):
            gm.acquire_client(fdb, "alice")

    def test_a_5xx_keeps_the_tokens(self, fdb, real_sdk):
        blob = _blob(expired=False)
        self._store(fdb, blob)
        real_sdk["api"] = _Resp(503)
        with pytest.raises(gm.GarminUnavailable):
            gm.acquire_client(fdb, "alice")
        assert gm.load_tokens(fdb, "alice") == {"tokenstore": blob}

    def test_a_rotation_is_saved_when_the_profile_fetch_then_fails(self, fdb, real_sdk):
        self._store(fdb, _blob(expired=True, refresh="r1"))
        real_sdk["refresh"] = _Resp(200, {
            "access_token": _jwt(time.time() + 86400), "refresh_token": "r2",
        })
        real_sdk["api"] = _Resp(503)
        with pytest.raises(gm.GarminUnavailable):
            gm.acquire_client(fdb, "alice")
        stored = json.loads(gm.load_tokens(fdb, "alice")["tokenstore"])
        assert stored["di_refresh_token"] == "r2"

    def test_a_working_connection_still_connects(self, fdb, real_sdk):
        self._store(fdb, _blob(expired=False))
        real_sdk["api"] = _Resp(200, {"displayName": "x", "fullName": "y"})
        adapter = gm.acquire_client(fdb, "alice")
        assert adapter is not None


class TestTheHealthJobCountsAnOutageAsAFailure:
    def test_an_unreachable_garmin_fails_the_run(self, tmp_path, fdb, monkeypatch):
        """Otherwise an outage that never clears passes as ok forever and the
        job's failure count and suspension notice never see it."""
        from istota.config import Config, UserConfig
        from istota.scheduler import _run_garmin_sync_inprocess

        gm.store_tokens(fdb, "alice", {"tokenstore": _TOKENSTORE})
        gm.set_adapter_factory(lambda: _adapter_whose_login_raises(
            _profile_failure(GarminConnectConnectionError("API Error 503 - ")),
        ))
        config = Config(
            db_path=fdb, temp_dir=tmp_path / "tmp", workspace_path=tmp_path / "ws",
            users={"alice": UserConfig()},
        )
        task = framework_db.Task(
            id=4, status="running", source_type="scheduled", user_id="alice",
            prompt="", skill="health", skill_args=json.dumps(["garmin-sync"]),
        )
        ok, text = _run_garmin_sync_inprocess(task, config, ["garmin-sync"])
        assert not ok
        assert json.loads(text)["error"] == "garmin_unreachable"
        assert gm.load_tokens(fdb, "alice") is not None
