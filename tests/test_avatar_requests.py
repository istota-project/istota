"""An avatar upload between the web process and the daemon (ISSUE-1506).

The web container cannot confine an image decoder, so the route leaves the
bytes for the daemon and waits. `tests/test_web_app_avatars.py` drives the routes.
"""

import asyncio
import io

import pytest
from PIL import Image

from istota import db, scheduler
from istota.config import Config, UserConfig, WebConfig
from istota.sandbox import decode_worker
from istota.webui import avatar_requests, avatars, daemon_requests, shutdown
from istota.webui.avatars import AvatarError


def _png(size=(300, 200)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, (9, 80, 200)).save(out, "PNG")
    return out.getvalue()


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    return Config(
        db_path=path, temp_dir=tmp_path / "tmp",
        users={"alice": UserConfig(), "bob": UserConfig()}, web=WebConfig(enabled=True),
    )


def _stored(config, user="alice"):
    with db.get_db(config.db_path) as conn:
        return avatars.get_user_avatar(conn, user)


def _staged(config) -> list:
    return list((config.temp_dir / ".avatar-upload").glob("*"))


def _leave(config, raw=None, user="alice", target="user"):
    return avatar_requests._leave_request(config, user, target, raw or _png(), "image/png")[0]


def _state(config, request_id, user="alice"):
    return daemon_requests.request_state(
        config, avatar_requests.AVATAR_NAMESPACE, user, request_id,
    )


class TestTheDaemonHalf:
    def test_it_stores_the_picture_and_answers_with_its_hash(self, config):
        assert avatar_requests.requests_pending(config) is False
        request_id = _leave(config)
        assert avatar_requests.requests_pending(config) is True

        avatar_requests.answer_pending(config)

        result = _state(config, request_id)["result"]
        stored = _stored(config)
        assert (result["hash"], result["bytes"]) == (stored.content_hash, len(stored.image))
        assert stored.source == avatars.SOURCE_UPLOAD
        assert avatar_requests.requests_pending(config) is False
        assert _staged(config) == []

    def test_the_bot_icon_goes_in_its_own_table(self, config):
        _leave(config, target="bot")
        avatar_requests.answer_pending(config)

        with db.get_db(config.db_path) as conn:
            assert avatars.get_bot_avatar(conn) is not None
        assert _stored(config) is None

    @pytest.mark.parametrize("raw, status", [(b"<svg/>", 415), (_png((4000, 3000)), 413)])
    def test_a_refusal_is_the_answer_and_stores_nothing(self, config, raw, status):
        request_id = _leave(config, raw)
        avatar_requests.answer_pending(config)

        assert _state(config, request_id)["result"]["status"] == status
        assert _stored(config) is None
        assert _staged(config) == []

    def test_the_daemon_holds_the_byte_cap_too(self, config):
        config.web.max_avatar_kb = 0
        request_id = _leave(config)
        avatar_requests.answer_pending(config)
        assert _state(config, request_id)["result"]["status"] == 413

    def test_a_file_name_that_is_a_path_opens_nothing(self, config, tmp_path):
        outside = tmp_path / "outside.png"
        outside.write_bytes(_png())
        for name in ("../../outside.png", str(outside), None):
            request_id = daemon_requests.queue(
                config, avatar_requests.AVATAR_NAMESPACE, "alice",
                {"target": "user", "staged": name}, max_pending=9,
            )
            avatar_requests.answer_pending(config)
            assert "error" in _state(config, request_id)["result"]
        assert _stored(config) is None
        assert outside.exists()

    def test_a_staged_link_is_not_followed(self, config, tmp_path):
        request_id = _leave(config)
        [staged] = _staged(config)
        outside = tmp_path / "outside.png"
        outside.write_bytes(_png())
        staged.unlink()
        staged.symlink_to(outside)

        avatar_requests.answer_pending(config)

        assert _state(config, request_id)["result"]["status"] == 503
        assert _stored(config) is None

    def test_another_users_answer_is_unknown(self, config):
        request_id = _leave(config)
        avatar_requests.answer_pending(config)
        assert _state(config, request_id, user="bob")["state"] == "unknown"

    def test_the_gate_spawns_only_when_something_waits(self, config, monkeypatch):
        spawned = []
        monkeypatch.setattr(
            scheduler, "_spawn_background_check", lambda name, *a, **k: spawned.append(name),
        )
        scheduler.poll_avatar_uploads(config, {})
        assert spawned == []
        _leave(config)
        scheduler.poll_avatar_uploads(config, {})
        assert spawned == ["avatar-upload"]


class TestTheWebHalf:
    def _store(self, config, user="alice"):
        return asyncio.wait_for(
            avatar_requests.store_upload(config, user, "user", _png(), None), 20,
        )

    async def _settled(self, config):
        for _ in range(200):
            if not _staged(config):
                return
            await asyncio.sleep(0.02)

    async def test_no_daemon_is_a_503_that_leaves_nothing_behind(self, config, monkeypatch):
        monkeypatch.setattr(avatar_requests, "WAIT_SECONDS", 0.2)
        monkeypatch.setattr(avatar_requests, "_LOOK_SECONDS", 0.02)

        with pytest.raises(AvatarError) as refused:
            await self._store(config)

        assert refused.value.status == 503
        await self._settled(config)
        assert _staged(config) == []
        assert avatar_requests.requests_pending(config) is False

    async def test_an_upload_taken_back_is_not_stored(self, config):
        """The page said it failed, so it must not appear later."""
        request_id, _ = avatar_requests._leave_request(config, "alice", "user", _png(), None)
        request = daemon_requests.next_request(config, avatar_requests.AVATAR_NAMESPACE)
        assert daemon_requests.withdraw(config, avatar_requests.AVATAR_NAMESPACE, request_id)

        assert avatar_requests._run(config, request)["status"] == 503
        assert _stored(config) is None

    async def test_an_answer_that_beat_the_deadline_is_the_answer(self, config, monkeypatch):
        monkeypatch.setattr(avatar_requests, "WAIT_SECONDS", 0.0)
        leave = avatar_requests._leave_request

        def leave_and_answer(*args):
            left = leave(*args)
            avatar_requests.answer_pending(config)
            return left

        monkeypatch.setattr(avatar_requests, "_leave_request", leave_and_answer)
        assert (await self._store(config))["hash"] == _stored(config).content_hash

    def test_an_answer_written_during_the_look_is_not_lost(self, config, monkeypatch):
        request_id = _leave(config)
        request = daemon_requests.next_request(config, avatar_requests.AVATAR_NAMESPACE)
        look, looks = db.shared_kv_get, []

        def swap_after_the_first_look(conn, *args):
            row = look(conn, *args)
            looks.append(args)
            if len(looks) == 1:
                daemon_requests.record_answered(
                    config, avatar_requests.AVATAR_NAMESPACE, request, {"hash": "x"},
                )
            return row

        monkeypatch.setattr(db, "shared_kv_get", swap_after_the_first_look)
        assert _state(config, request_id)["state"] == "pending"
        assert _state(config, request_id)["state"] == "answered"

    async def test_a_client_that_goes_away_takes_its_request_back(self, config, monkeypatch):
        monkeypatch.setattr(avatar_requests, "_LOOK_SECONDS", 0.02)
        waiting = asyncio.ensure_future(
            avatar_requests.store_upload(config, "alice", "user", _png(), None),
        )
        for _ in range(200):
            if avatar_requests.requests_pending(config):
                break
            await asyncio.sleep(0.02)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        await self._settled(config)
        assert avatar_requests.requests_pending(config) is False

    async def test_a_stopping_web_process_does_not_wait(self, config, monkeypatch):
        monkeypatch.setattr(shutdown, "_shutting_down", True)
        with pytest.raises(AvatarError) as refused:
            await self._store(config)
        assert refused.value.status == 503

    async def test_a_user_may_not_fill_the_queue(self, config):
        for _ in range(avatar_requests.MAX_PENDING_PER_USER):
            _leave(config)
        before = len(_staged(config))

        with pytest.raises(AvatarError) as refused:
            await self._store(config)

        assert refused.value.status == 429
        assert len(_staged(config)) == before

    async def test_it_decodes_nothing_itself(self, config, monkeypatch):
        monkeypatch.setattr(avatar_requests, "WAIT_SECONDS", 0.1)
        monkeypatch.setattr(
            decode_worker, "decode", lambda *a, **k: pytest.fail("the web half decoded"),
        )
        with pytest.raises(AvatarError):
            await self._store(config)
