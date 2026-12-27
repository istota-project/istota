"""Finished tasks' scratch directories (ISSUE-1514).

The tree is the task's own to write, so most of this is about what a hostile
one can make the daemon delete.
"""

import logging
import os
import socket

import pytest

from istota import db, scheduler
from istota.config import DeveloperConfig, UserConfig
from istota.scheduler import check_scratch_sweep


@pytest.fixture
def config(tmp_path, make_config):
    config = make_config(
        db_path=tmp_path / "istota.db",
        users={"alice": UserConfig(), "bob": UserConfig()},
        developer=DeveloperConfig(enabled=True, repos_dir=str(tmp_path / "repos")),
    )
    db.init_db(config.db_path)
    for user in ("alice", "bob"):
        (tmp_path / "repos" / user).mkdir(parents=True)
    # As if every id up to here had been issued, and its row deleted since.
    with db.get_db(config.db_path) as conn:
        conn.execute(
            "INSERT INTO sqlite_sequence (name, seq) VALUES ('tasks', 1000000)"
        )
    return config


@pytest.fixture
def home(config, tmp_path):
    return tmp_path / "repos" / "alice"


def _task(config, status, user_id="alice"):
    with db.get_db(config.db_path) as conn:
        task_id = db.create_task(conn, prompt="x", user_id=user_id, source_type="cli")
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, task_id))
    return task_id


def _deleted_task(config):
    task_id = _task(config, "completed")
    with db.get_db(config.db_path) as conn:
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
    return task_id


def _scratch(home, task_id):
    path = home / f"scratch-{task_id}"
    (path / "venv" / "lib").mkdir(parents=True)
    (path / "venv" / "lib" / "big").write_text("x")
    return path


class TestWhichDirectoriesGo:
    @pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
    def test_a_finished_tasks_directory_goes(self, config, home, status):
        path = _scratch(home, _task(config, status))
        assert check_scratch_sweep(config) == 1
        assert not path.exists()
        assert home.is_dir()

    def test_a_task_with_no_row_left_counts_as_finished(self, config, home):
        path = _scratch(home, _deleted_task(config))
        assert check_scratch_sweep(config) == 1
        assert not path.exists()

    def test_a_number_no_task_ever_had_stays(self, config, home):
        path = _scratch(home, 20261227)
        assert check_scratch_sweep(config) == 0
        _task(config, "completed")
        assert check_scratch_sweep(config) == 0
        assert path.is_dir()

    @pytest.mark.parametrize(
        "status", ["pending", "locked", "running", "pending_confirmation"],
    )
    def test_an_unfinished_tasks_directory_stays(self, config, home, status):
        path = _scratch(home, _task(config, status))
        assert check_scratch_sweep(config) == 0
        assert (path / "venv" / "lib" / "big").exists()

    def test_another_users_task_id_stays(self, config, home):
        path = _scratch(home, _task(config, "completed", user_id="bob"))
        assert check_scratch_sweep(config) == 0
        assert path.is_dir()

    @pytest.mark.parametrize("name", [
        "scratch-", "scratch-1a", "scratch-01", "scratch--1", "scratch-1.bak",
        "scratch-1\n", "Scratch-1", "my-scratch-1", "scratch-\u0661", "project",
        "scratch-" + "9" * 40,
    ])
    def test_a_name_that_only_resembles_the_pattern_stays(self, config, home, name):
        (home / name).mkdir()
        assert check_scratch_sweep(config) == 0
        assert (home / name).is_dir()

    def test_only_directly_under_the_users_own_subtree(self, config, home):
        nested = home / "project" / "scratch-987654"
        nested.mkdir(parents=True)
        above = home.parent / "scratch-987654"
        above.mkdir()
        assert check_scratch_sweep(config) == 0
        assert nested.is_dir() and above.is_dir()

    def test_a_directory_of_no_configured_user_stays(self, config, home):
        path = _scratch(home.parent / "mallory", 987654)
        assert check_scratch_sweep(config) == 0
        assert path.is_dir()

    def test_a_database_that_cannot_be_read_deletes_nothing(
        self, config, home, monkeypatch,
    ):
        path = _scratch(home, 987654)

        def broken(*_args):
            raise OSError("no database")

        monkeypatch.setattr(db, "get_task", broken)
        assert check_scratch_sweep(config) == 0
        assert path.is_dir()

    def test_developer_off_or_a_relative_root_does_nothing(self, config, home, monkeypatch):
        path = _scratch(home, 987654)
        config.developer.enabled = False
        assert check_scratch_sweep(config) == 0
        config.developer.enabled = True
        config.developer.repos_dir = "repos"
        monkeypatch.chdir(home.parent.parent)
        assert check_scratch_sweep(config) == 0
        assert path.is_dir()


class TestAHostileTree:
    @pytest.fixture
    def outside(self, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "keep").write_text("keep")
        outside.chmod(0o755)
        return outside

    def test_links_go_and_their_targets_stay(self, config, home, outside):
        path = _scratch(home, 987654)
        (path / "file").symlink_to(outside / "keep")
        (path / "dir").symlink_to(outside)
        (path / "dangling").symlink_to(outside / "none")
        assert check_scratch_sweep(config) == 1
        assert not path.exists()
        assert (outside / "keep").read_text() == "keep"

    def test_a_link_by_the_scratch_name_is_unlinked(self, config, home, outside):
        (home / "scratch-987654").symlink_to(outside)
        assert check_scratch_sweep(config) == 1
        assert not (home / "scratch-987654").is_symlink()
        assert (outside / "keep").exists()

    def test_a_link_in_place_of_the_users_directory_is_refused(self, config, home, outside):
        (outside / "scratch-987654").mkdir()
        home.rmdir()
        home.symlink_to(outside)
        assert check_scratch_sweep(config) == 0
        assert (outside / "scratch-987654").is_dir()

    def test_fifos_and_sockets_go(self, config, home, monkeypatch):
        path = _scratch(home, 987654)
        os.mkfifo(path / "fifo")
        # Bound by a short relative name: a socket path has a low length limit.
        monkeypatch.chdir(path)
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind("sock")
        monkeypatch.chdir(home)
        assert check_scratch_sweep(config) == 1
        assert not path.exists()

    @pytest.mark.parametrize("mode", [0o000, 0o300, 0o500])
    def test_a_directory_closed_to_the_daemon_goes(self, config, home, mode):
        path = _scratch(home, 987654)
        (path / "venv" / "lib").chmod(mode)
        (path / "venv").chmod(mode)
        path.chmod(mode)
        assert check_scratch_sweep(config) == 1
        assert not path.exists()

    def test_a_link_swapped_in_for_a_closed_directory_is_not_opened_up(
        self, config, home, outside, monkeypatch,
    ):
        """The chmod is the one step that could follow a link by name."""
        path = home / "scratch-987654"
        closed = path / "closed"
        closed.mkdir(parents=True)
        closed.chmod(0)
        real = scheduler._open_up_sweep_dir
        swapped = []

        def racing(parent_fd, name, seen):
            if name == "closed" and not swapped:
                swapped.append(True)
                closed.rmdir()
                closed.symlink_to(outside)
            real(parent_fd, name, seen)

        monkeypatch.setattr(scheduler, "_open_up_sweep_dir", racing)
        check_scratch_sweep(config)
        assert swapped
        assert outside.stat().st_mode & 0o777 == 0o755
        assert (outside / "keep").exists()

    def test_a_directory_swapped_for_a_link_mid_walk_is_not_followed(
        self, config, home, outside, monkeypatch,
    ):
        path = home / "scratch-987654"
        inner = path / "inner"
        inner.mkdir(parents=True)
        for name in ("keep", "other"):
            (inner / name).write_text("task")
        real_unlink = os.unlink
        swapped = []

        def racing(name, *args, **kwargs):
            real_unlink(name, *args, **kwargs)
            if not swapped:
                swapped.append(True)
                inner.rename(path / "moved")
                inner.symlink_to(outside)

        monkeypatch.setattr(os, "unlink", racing)
        check_scratch_sweep(config)
        monkeypatch.undo()
        assert swapped
        assert (outside / "keep").read_text() == "keep"
        # What the race left behind goes at the next sweep.
        check_scratch_sweep(config)
        assert not path.exists()
        assert (outside / "keep").read_text() == "keep"

    def test_a_tree_past_the_depth_cap_goes(self, config, home, monkeypatch):
        path = home / "scratch-987654"
        path.mkdir()
        # By descriptor: the path is past PATH_MAX.
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        for _ in range(scheduler._TEMP_SWEEP_MAX_DEPTH * 20):
            os.close(os.open("file", os.O_CREAT | os.O_WRONLY, dir_fd=fd))
            os.mkdir("directory", dir_fd=fd)
            child = os.open("directory", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        os.close(fd)

        deepest = []
        real_open = scheduler._open_temp_sweep_child

        def counting(*args):
            child = real_open(*args)
            deepest.append(child)
            return child

        monkeypatch.setattr(scheduler, "_open_temp_sweep_child", counting)
        assert check_scratch_sweep(config) == 1
        assert not path.exists()
        # Descriptors are reused lowest first, so the highest is how many were open.
        assert max(deepest) - min(deepest) <= scheduler._TEMP_SWEEP_MAX_DEPTH + 8

    def test_what_cannot_be_deleted_is_logged_and_tried_again(
        self, config, home, monkeypatch, caplog,
    ):
        path = _scratch(home, 987654)
        real_unlink = os.unlink

        def refused(*_args, **_kwargs):
            raise PermissionError(1, "Operation not permitted")

        monkeypatch.setattr(os, "unlink", refused)
        with caplog.at_level(logging.WARNING, logger="istota.scheduler"):
            assert check_scratch_sweep(config) == 0
        assert str(path) in caplog.text
        monkeypatch.setattr(os, "unlink", real_unlink)
        assert check_scratch_sweep(config) == 1
        assert not path.exists()
