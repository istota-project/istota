"""Whose work `istota task` and `istota repl` may start (#1447).

Both took any name: `task` without `-u` ran as `testuser`, and a mistyped user
got a row the daemon then ran as a billed model call. These go through
`cli.main()` with a config file, so the parser and the profile overlay are part
of what is tested.
"""

import pytest

from istota import cli, db, repl, user_profiles


@pytest.fixture
def install(tmp_path, monkeypatch):
    """A config naming alice, a profile-only bob, and every model call recorded."""
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "admins"))
    database = tmp_path / "istota.db"
    db.init_db(database)
    user_profiles.ensure_profile(database, "bob")
    config = tmp_path / "config.toml"
    config.write_text(
        f'db_path = "{database}"\ntemp_dir = "{tmp_path / "tmp"}"\n'
        f'workspace_path = "{tmp_path}"\n[users.alice]\n'
    )
    monkeypatch.setattr(cli, "setup_logging", lambda *a, **kw: None)
    monkeypatch.setattr("istota.llm.providers.resolve_process_auth", lambda config: None)
    ran = []

    def execute(task, config, resources, **kwargs):
        ran.append(task.user_id)
        return True, "done", None, None

    monkeypatch.setattr("istota.executor.execute_task", execute)
    monkeypatch.setattr(repl, "run_session", lambda config, **kw: ran.append(kw["user_id"]))

    def run(*argv):
        monkeypatch.setattr("sys.argv", ["istota", "-c", str(config), *argv])
        try:
            cli.main()
        except SystemExit as exc:
            return exc.code
        return 0

    def rows():
        with db.get_db(database) as conn:
            return [row["user_id"] for row in conn.execute("SELECT user_id FROM tasks")]

    run.ran, run.rows, run.admins = ran, rows, tmp_path / "admins"
    return run


@pytest.mark.parametrize("flags", [[], ["-x"], ["--dry-run"], ["-x", "--dry-run"]])
def test_a_task_without_a_user_is_refused(install, capsys, flags):
    assert install("task", "hello", *flags) == 2
    assert "-u/--user" in capsys.readouterr().err
    assert install.rows() == [] and install.ran == []


@pytest.mark.parametrize("user", ["alcie", "testuser", "", ".."])
@pytest.mark.parametrize("flags", [[], ["-x"], ["--dry-run"], ["-x", "--dry-run"]])
def test_a_task_for_an_unknown_user_is_refused(install, capsys, user, flags):
    assert install("task", "hello", "-u", user, *flags) == 1
    assert f"Error: no configured user {user!r}" in capsys.readouterr().err
    assert install.rows() == [] and install.ran == []


def test_an_unknown_user_is_refused_before_the_prompt_is_read(install, monkeypatch):
    class Unread:
        def read(self):
            raise AssertionError("asked for a prompt first")

    monkeypatch.setattr("sys.stdin", Unread())
    assert install("task", "-u", "alcie") == 1


@pytest.mark.parametrize("typed,stored", [("alice", "alice"), ("ALICE", "alice"), ("bob", "bob"), ("Bob", "bob")])
def test_a_known_user_is_accepted(install, typed, stored):
    """bob has no `[users.bob]`, only a profile row, as a user added later has."""
    assert install("task", "hello", "-u", typed) == 0
    assert install("task", "hello", "-u", typed, "--dry-run") == 0
    assert install("repl", "-u", typed) == 0
    assert install.rows() == [stored]
    assert install.ran == [stored, stored]


@pytest.mark.parametrize("user", ["alcie", ""])
def test_a_repl_for_an_unknown_user_is_refused(install, capsys, user):
    """An empty name is a mistake too, not a request for the default."""
    install.admins.write_text("alice\n")
    assert install("repl", "-u", user) == 1
    assert f"Error: no configured user {user!r}" in capsys.readouterr().err
    assert install.ran == []


def test_a_repl_without_a_user_takes_an_admin_who_is_configured(install, capsys):
    """The admins file is a list of names, and can hold one that is no user."""
    install.admins.write_text("Aaron\nBob\n")
    assert install("repl") == 0
    assert install.ran == ["bob"]
    install.admins.write_text("alcie\n")
    assert install("repl") == 1
    assert "could not infer a user; pass -u/--user" in capsys.readouterr().err
    assert install.ran == ["bob"]
