"""The WhatsApp state directory, and the one-time move into it (ISSUE-1216).

The Baileys sidecar used to mount the daemon's whole state directory, master
key and databases included, for three things in it: its socket, the paired
session and the media staging directory. Those now live in
`{db_path.parent}/whatsapp`, which on the compose stack is a volume of its own,
and an existing install's copies are moved there once, when the daemon starts
the bridge.

The move is the part that can lose a WhatsApp account, so most of these are
about what it does when it cannot finish: the old files stay where they were,
no marker is written, and a later start picks up where it stopped.
"""

from __future__ import annotations

import logging
import os
import shutil
import socket
import stat
import tempfile
import time
from pathlib import Path

import pytest

from istota import db
from istota.config import Config, UserConfig
from istota.transport.whatsapp import (
    baileys_bridge,
    baileys_runtime,
    media,
    state_dir as wa_state,
    state_move,
)

from .support.whatsapp_config import build_whatsapp_config


@pytest.fixture(autouse=True)
def _no_quiet_wait(monkeypatch):
    """Every tree here was written a moment ago; the wait has its own tests."""
    monkeypatch.setattr(state_move, "QUIET_SECONDS", 0.0)


def _config(tmp_path, *, provider="baileys", enabled=True, **baileys) -> Config:
    path = tmp_path / "db" / "istota.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    db.init_db(path)
    return Config(
        db_path=path,
        temp_dir=tmp_path / "tmp",
        users={"alice": UserConfig()},
        whatsapp=build_whatsapp_config(
            enabled=enabled, provider=provider,
            business_phone_number="+15551230000", **baileys,
        ),
    )


def _old_layout(config: Config) -> dict[str, Path]:
    """An install from before the move: all three beside the database."""
    root = Path(config.db_path).parent
    session = root / baileys_bridge.SESSION_DIR_NAME
    session.mkdir(mode=0o700)
    (session / "creds.json").write_text('{"me": "paired"}')
    os.chmod(session / "creds.json", 0o600)
    (session / "pre-key-1.json").write_text('{"k": 1}')
    os.chmod(session / "pre-key-1.json", 0o600)
    archive = root / f"{baileys_bridge.SESSION_DIR_NAME}.20260101T120000Z"
    archive.mkdir(mode=0o700)
    (archive / "creds.json").write_text('{"me": "older"}')
    os.chmod(archive / "creds.json", 0o600)
    staging = root / media.MEDIA_DIR_NAME
    staging.mkdir(mode=0o700)
    (staging / "abc-123.jpg").write_bytes(b"\xff\xd8photo")
    return {"session": session, "archive": archive, "media": staging}


class TestTheLayout:
    def test_the_socket_session_and_media_share_one_directory(self, tmp_path):
        """The property the volume depends on: everything the sidecar needs
        is under one directory, and nothing else under `db_path.parent` is."""
        config = _config(tmp_path)
        root = wa_state.state_dir(config)

        assert root == Path(config.db_path).parent / "whatsapp"
        assert baileys_bridge.default_socket_path(config).parent == root
        assert baileys_bridge.default_session_dir(config).parent == root
        assert media.default_media_dir(config).parent == root

    def test_a_configured_session_dir_still_wins(self, tmp_path):
        config = _config(tmp_path, session_dir=str(tmp_path / "elsewhere"))

        assert baileys_bridge.default_session_dir(config) == tmp_path / "elsewhere"


class TestTheMove:
    def test_an_old_install_is_moved_and_the_old_copies_removed(self, tmp_path):
        config = _config(tmp_path)
        old = _old_layout(config)
        root = wa_state.state_dir(config)

        assert state_move.settle(config) is True

        session = root / baileys_bridge.SESSION_DIR_NAME
        assert (session / "creds.json").read_text() == '{"me": "paired"}'
        assert stat.S_IMODE(session.stat().st_mode) == 0o700
        assert stat.S_IMODE((session / "creds.json").stat().st_mode) == 0o600
        assert (root / old["archive"].name / "creds.json").read_text() == '{"me": "older"}'
        assert (root / media.MEDIA_DIR_NAME / "abc-123.jpg").read_bytes() == b"\xff\xd8photo"
        assert (root / wa_state.MOVED_MARKER).is_file()
        assert stat.S_IMODE(root.stat().st_mode) == 0o700
        for path in old.values():
            assert not path.exists(), path

    def test_the_moved_session_is_the_one_the_bridge_finds(self, tmp_path):
        config = _config(tmp_path)
        _old_layout(config)

        state_move.settle(config)

        session = baileys_bridge.default_session_dir(config)
        assert baileys_bridge.dir_holds_a_session(session)
        assert [p.name for p in baileys_bridge.session_archives(session)] == [
            f"{baileys_bridge.SESSION_DIR_NAME}.20260101T120000Z",
        ]

    def test_a_fresh_install_has_nothing_to_move_and_is_marked(self, tmp_path):
        config = _config(tmp_path)

        assert state_move.settle(config) is True
        assert (wa_state.state_dir(config) / wa_state.MOVED_MARKER).is_file()

    def test_a_marked_directory_is_left_alone(self, tmp_path):
        """Once is once: a session appearing at the old path later is not
        copied over the one in use."""
        config = _config(tmp_path)
        state_move.settle(config)
        live = baileys_bridge.default_session_dir(config)
        live.mkdir(mode=0o700)
        (live / "creds.json").write_text("live")
        old = _old_layout(config)

        assert state_move.settle(config) is True

        assert (live / "creds.json").read_text() == "live"
        assert (old["session"] / "creds.json").exists()

    def test_the_stale_socket_beside_the_database_is_removed(self, tmp_path):
        config = _config(tmp_path)
        # AF_UNIX paths are capped near 104 bytes on macOS.
        short = Path(tempfile.mkdtemp(prefix="wa-"))
        try:
            config.db_path = short / "istota.db"
            sock_path = short / baileys_bridge.SOCKET_NAME
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(sock_path))
            server.close()

            assert state_move.settle(config) is True
            assert not sock_path.exists()
        finally:
            shutil.rmtree(short, ignore_errors=True)

    def test_a_configured_session_dir_is_not_moved(self, tmp_path):
        """The operator put it there; the move is for the default layout."""
        config = _config(tmp_path, session_dir=str(tmp_path / "db" / "whatsapp-baileys-session"))
        old = _old_layout(config)

        assert state_move.settle(config) is True

        assert (old["session"] / "creds.json").read_text() == '{"me": "paired"}'
        assert not (wa_state.state_dir(config) / baileys_bridge.SESSION_DIR_NAME).exists()
        assert (wa_state.state_dir(config) / media.MEDIA_DIR_NAME / "abc-123.jpg").exists()


class TestAMoveThatCannotFinish:
    def test_a_differing_session_at_the_new_path_refuses_and_keeps_both(
        self, tmp_path, caplog,
    ):
        config = _config(tmp_path)
        old = _old_layout(config)
        clash = wa_state.state_dir(config) / baileys_bridge.SESSION_DIR_NAME
        clash.mkdir(parents=True, mode=0o700)
        (clash / "creds.json").write_text('{"me": "someone else"}')

        with caplog.at_level(logging.ERROR):
            assert state_move.settle(config) is False

        assert (old["session"] / "creds.json").read_text() == '{"me": "paired"}'
        assert (clash / "creds.json").read_text() == '{"me": "someone else"}'
        assert not (wa_state.state_dir(config) / wa_state.MOVED_MARKER).exists()
        assert "whatsapp.state_move_failed" in caplog.text

    def test_an_extra_file_at_the_new_path_refuses(self, tmp_path):
        """A session directory is a credential: one assembled from two
        sources is refused rather than merged."""
        config = _config(tmp_path)
        old = _old_layout(config)
        clash = wa_state.state_dir(config) / baileys_bridge.SESSION_DIR_NAME
        clash.mkdir(parents=True, mode=0o700)
        (clash / "app-state-sync-key-x.json").write_text("{}")

        assert state_move.settle(config) is False
        assert (old["session"] / "creds.json").exists()
        assert not (wa_state.state_dir(config) / wa_state.MOVED_MARKER).exists()
        # Refused before anything was written into somebody else's directory.
        assert sorted(p.name for p in clash.iterdir()) == ["app-state-sync-key-x.json"]

    def test_a_copy_that_fails_part_way_keeps_the_old_files_and_a_rerun_finishes(
        self, tmp_path, monkeypatch,
    ):
        config = _config(tmp_path)
        old = _old_layout(config)
        real_copy = state_move.shutil.copyfileobj
        calls = {"n": 0}

        def failing_copy(fsrc, fdst, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                fdst.write(b"half")
                raise OSError(28, "No space left on device")
            return real_copy(fsrc, fdst, *args, **kwargs)

        monkeypatch.setattr(state_move.shutil, "copyfileobj", failing_copy)
        assert state_move.settle(config) is False
        for path in old.values():
            assert path.is_dir(), path
        assert (old["session"] / "creds.json").read_text() == '{"me": "paired"}'
        assert not (wa_state.state_dir(config) / wa_state.MOVED_MARKER).exists()

        monkeypatch.setattr(state_move.shutil, "copyfileobj", real_copy)
        assert state_move.settle(config) is True
        session = wa_state.state_dir(config) / baileys_bridge.SESSION_DIR_NAME
        assert (session / "creds.json").read_text() == '{"me": "paired"}'
        assert (session / "pre-key-1.json").read_text() == '{"k": 1}'
        assert sorted(p.name for p in session.iterdir()) == ["creds.json", "pre-key-1.json"]
        for path in old.values():
            assert not path.exists(), path

    def test_a_failed_verification_deletes_nothing(self, tmp_path, monkeypatch):
        config = _config(tmp_path)
        old = _old_layout(config)
        monkeypatch.setattr(state_move.filecmp, "cmp", lambda *a, **k: False)

        assert state_move.settle(config) is False
        for path in old.values():
            assert path.is_dir(), path
        assert not (wa_state.state_dir(config) / wa_state.MOVED_MARKER).exists()

    def test_a_symlink_in_the_old_session_refuses(self, tmp_path):
        config = _config(tmp_path)
        old = _old_layout(config)
        (old["session"] / "creds.json.bak").symlink_to(tmp_path / "anywhere")

        assert state_move.settle(config) is False
        assert (old["session"] / "creds.json").exists()


    def test_a_source_that_changed_after_a_failed_run_is_still_moved(
        self, tmp_path, monkeypatch,
    ):
        """The new tree is this module's own until the marker, so a re-run
        brings its copy up to date rather than refusing over it for good."""
        config = _config(tmp_path)
        old = _old_layout(config)
        real = state_move._verify_same

        def racing(src, dst, strict):
            if src.name == baileys_bridge.SESSION_DIR_NAME:
                (old["session"] / "creds.json").write_text('{"me": "rotated"}')
                (old["session"] / "pre-key-1.json").unlink()
            return real(src, dst, strict)

        monkeypatch.setattr(state_move, "_verify_same", racing)
        assert state_move.settle(config) is False
        assert (old["session"] / "creds.json").read_text() == '{"me": "rotated"}'

        monkeypatch.setattr(state_move, "_verify_same", real)
        assert state_move.settle(config) is True

        session = wa_state.state_dir(config) / baileys_bridge.SESSION_DIR_NAME
        assert (session / "creds.json").read_text() == '{"me": "rotated"}'
        assert not (session / "pre-key-1.json").exists()
        assert not (wa_state.state_dir(config) / state_move.IN_PROGRESS).exists()
        assert not old["session"].exists()

    def test_a_live_old_sidecar_is_waited_for_and_then_refused(
        self, tmp_path, monkeypatch,
    ):
        """The previous release's sidecar writes `sidecar.log` every two
        seconds with no daemon. Copying under it would lose its last writes."""
        monkeypatch.setattr(state_move, "QUIET_SECONDS", 3600.0)
        monkeypatch.setattr(state_move, "QUIET_WAIT_SECONDS", 0.0)
        config = _config(tmp_path)
        old = _old_layout(config)

        assert state_move.settle(config) is False

        assert (old["session"] / "creds.json").exists()
        assert not (wa_state.state_dir(config) / baileys_bridge.SESSION_DIR_NAME).exists()

    def test_a_tree_that_goes_quiet_is_moved(self, tmp_path, monkeypatch):
        monkeypatch.setattr(state_move, "QUIET_SECONDS", 60.0)
        config = _config(tmp_path)
        old = _old_layout(config)
        past = time.time() - 120
        for path in [*old.values(), *(p for d in old.values() for p in d.iterdir())]:
            os.utime(path, (past, past), follow_symlinks=False)

        assert state_move.settle(config) is True

    def test_media_a_cloud_receiver_staged_at_the_new_path_does_not_refuse(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        _old_layout(config)
        staged = wa_state.state_dir(config) / media.MEDIA_DIR_NAME
        staged.mkdir(parents=True, mode=0o700)
        (staged / "cloud-1.jpg").write_bytes(b"cloud")

        assert state_move.settle(config) is True

        assert (staged / "cloud-1.jpg").read_bytes() == b"cloud"
        assert (staged / "abc-123.jpg").exists()


class TestTheDoctorCheck:
    def test_a_pending_move_fails_rather_than_asking_for_a_pairing(self, tmp_path):
        from istota import doctor

        config = _config(tmp_path)
        _old_layout(config)

        result = next(
            r for r in doctor.run_checks(config, only=("whatsapp.baileys_session",), probe=False)
            if r.name == "whatsapp.baileys_session"
        )

        assert result.status == doctor.FAIL
        assert "whatsapp.state_move_failed" in result.remedy
        assert "Do not pair" in result.remedy

    def test_a_moved_install_is_examined_as_before(self, tmp_path):
        from istota import doctor

        config = _config(tmp_path)
        _old_layout(config)
        state_move.settle(config)

        result = next(
            r for r in doctor.run_checks(config, only=("whatsapp.baileys_session",), probe=False)
            if r.name == "whatsapp.baileys_session"
        )

        assert result.status == doctor.OK


class TestTheBridgeStart:
    @pytest.fixture(autouse=True)
    def _no_leaked_bridge(self):
        yield
        baileys_bridge.clear_active_bridge()

    def test_a_failed_move_starts_no_bridge(self, tmp_path, monkeypatch, caplog):
        config = _config(tmp_path)
        monkeypatch.setattr(state_move, "settle", lambda cfg: False)
        constructed = []
        monkeypatch.setattr(
            baileys_bridge, "BaileysBridge",
            lambda *a, **k: constructed.append(1),
        )

        assert baileys_runtime.start_baileys_bridge(config) is False
        assert constructed == []
        assert baileys_bridge.active_bridge() is None

    def test_a_cloud_deployment_moves_nothing(self, tmp_path):
        config = _config(tmp_path, provider="whatsapp_cloud")
        old = _old_layout(config)

        assert baileys_runtime.start_baileys_bridge(config) is False

        assert (old["session"] / "creds.json").exists()
        assert not (wa_state.state_dir(config) / wa_state.MOVED_MARKER).exists()
