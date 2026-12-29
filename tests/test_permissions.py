"""The `develop` permission: who holds it, who can change it, and what taking it away stops."""

import json
import logging
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from istota import cli, db, permissions, user_profiles
from istota.config import Config, UserConfig
from istota.credentials import forge_accounts
from istota.lib import toml_write
from istota.maintenance import removal_archive
from istota.settings_plan import engine
from istota.settings_plan.schema import SchemaError, parse_plan
from istota.skills._loader import (
    effective_disabled_skills,
    eligible_skill_names,
    expand_companions,
    load_skill_index,
    user_skill_names,
)


@pytest.fixture
def config(tmp_path):
    (tmp_path / "state").mkdir()
    cfg = Config(
        db_path=tmp_path / "state" / "istota.db", temp_dir=tmp_path / "temp",
        admin_users={"alice"}, users={"alice": UserConfig(), "bob": UserConfig()},
    )
    db.init_db(cfg.db_path)
    for user in ("alice", "bob"):
        user_profiles.ensure_profile(cfg.db_path, user)
    return cfg


def _give(config, holder_id="bob", kind="user"):
    with db.get_db(config.db_path) as conn:
        permissions.grant(conn, kind, holder_id, "develop", by="alice")


def _running(config, user_id="bob"):
    """A running task of the user, and one still waiting."""
    with db.get_db(config.db_path) as conn:
        running = db.create_task(conn, prompt="p", user_id=user_id)
        conn.execute("UPDATE tasks SET status = 'running', worker_pid = 4242 WHERE id = ?", (running,))
        return running, db.create_task(conn, prompt="q", user_id=user_id)


def _stopped(config, ids):
    with db.get_db(config.db_path) as conn:
        running, waiting = (db.get_task(conn, i) for i in ids)
        flag = conn.execute("SELECT cancel_requested FROM tasks WHERE id = ?", (ids[0],)).fetchone()[0]
    return bool(flag), running.status, waiting.status


def _held(config, user_id="bob"):
    with db.get_db(config.db_path) as conn:
        return permissions.held(conn, "user", user_id)


class TestWhoHoldsIt:
    def test_an_admin_needs_no_row_and_no_database(self, config):
        with patch.object(db, "get_db_if_present", side_effect=AssertionError):
            assert permissions.may(None, config, "alice", "develop") is True

    @pytest.mark.parametrize("passed", [True, False])
    def test_a_user_holds_it_with_a_row_and_not_without(self, config, passed):
        def ask():
            if not passed:
                return permissions.may(None, config, "bob", "develop")
            with db.get_db(config.db_path) as conn:
                return permissions.may(conn, config, "bob", "develop")

        assert ask() is False
        _give(config)
        assert ask() is True

    def test_a_groups_row_gives_its_members_nothing(self, config):
        with db.get_db(config.db_path) as conn:
            conn.execute("INSERT INTO groups (group_id, display_name, created_by) "
                         "VALUES ('household', 'Household', 'alice')")
            conn.execute("INSERT INTO group_members (group_id, user_id, role, added_by) "
                         "VALUES ('household', 'bob', 'member', 'alice')")
            assert db.is_group_member(conn, "household", "bob")
        _give(config, "household", "group")
        # Nor does one whose id is the user's.
        _give(config, "bob", "group")
        assert permissions.may(None, config, "bob", "develop") is False

    def test_a_read_error_is_a_no(self, config, caplog):
        _give(config)
        with db.get_db(config.db_path) as conn:
            conn.execute("DROP TABLE permissions")
        with caplog.at_level(logging.WARNING, logger="istota.permissions"):
            assert permissions.may(None, config, "bob", "develop") is False
        assert "OperationalError" in caplog.text
        assert permissions.may(None, config, "alice", "develop") is True

    def test_a_missing_database_is_a_no_and_is_not_made(self, config):
        config.db_path = config.db_path.with_name("absent.db")
        assert permissions.may(None, config, "bob", "develop") is False
        assert not config.db_path.exists()

    def test_an_unknown_name_raises(self, config):
        with db.get_db(config.db_path) as conn:
            for call in (
                lambda: permissions.may(conn, config, "alice", "deploy"),
                lambda: permissions.grant(conn, "user", "bob", "deploy", by="alice"),
                lambda: permissions.revoke(conn, "user", "bob", "deploy"),
                lambda: permissions.grant(conn, "robot", "bob", "develop", by="alice"),
            ):
                with pytest.raises(ValueError):
                    call()

    def test_the_first_grant_is_the_one_kept(self, config):
        with db.get_db(config.db_path) as conn:
            assert permissions.grant(conn, "user", "bob", "develop", by="alice") is True
            assert permissions.grant(conn, "user", "bob", "develop", by="cli") is False
            row = conn.execute("SELECT granted_by, granted_at FROM permissions").fetchone()
        assert row["granted_by"] == "alice" and row["granted_at"]


class TestTakingItAway:
    def _take(self, config, user_id="bob", on=False):
        with db.get_db(config.db_path) as conn:
            return permissions.set_for_user(conn, config, user_id, {"develop": on}, by="alice")

    def test_it_stops_the_users_tasks_and_no_one_elses(self, config):
        _give(config)
        bobs, others = _running(config), _running(config, "alice")
        change = self._take(config)
        assert (change.changed, change.pids) == (["develop"], [4242])
        assert _stopped(config, bobs) == (True, "running", "cancelled")
        assert _stopped(config, others) == (False, "running", "pending")

    def test_what_the_user_did_not_hold_stops_nothing(self, config):
        ids = _running(config)
        assert self._take(config) == permissions.Change()
        assert _stopped(config, ids) == (False, "running", "pending")

    def test_an_admin_keeps_working(self, config):
        _give(config, "alice")
        ids = _running(config, "alice")
        change = self._take(config, "alice")
        assert (change.changed, change.pids) == (["develop"], [])
        assert _stopped(config, ids)[0] is False

    def test_giving_it_stops_nothing(self, config):
        ids = _running(config)
        assert self._take(config, on=True).changed == ["develop"]
        assert _stopped(config, ids) == (False, "running", "pending")


def test_a_removed_account_leaves_no_permission_to_the_next(config):
    _give(config)
    _give(config, "bob", "group")
    report = removal_archive.remove_user(config, "bob")
    assert report.complete, report.problems
    manifest = json.loads((report.archive / "manifest.json").read_text())
    assert manifest["steps"]["permissions"] == {"develop": 1}
    user_profiles.ensure_profile(config.db_path, "bob")
    assert permissions.may(None, config, "bob", "develop") is False
    # A group of that name is somebody else's.
    with db.get_db(config.db_path) as conn:
        assert permissions.held(conn, "group", "bob") == ["develop"]


# --- the skills that need it ------------------------------------------------


GATED = {"developer", "code_review"}


@pytest.fixture(scope="module")
def index():
    return load_skill_index(Path("/nonexistent-operator-skills-dir"))


class TestTheSkills:
    def test_the_menu_the_companions_and_the_picker_follow_it(self, config, index):
        def seen(user_id):
            disabled = effective_disabled_skills(config, user_id, index)
            gates = {"is_admin": config.is_admin(user_id), "disabled_skills": disabled}
            menu = eligible_skill_names(index, set(), **gates)
            companions = expand_companions(["developer"], index, **gates)
            picker = user_skill_names(config, user_id, index, count_user_disabled=True)
            return GATED & set(menu), "code_review" in companions, GATED & set(picker)

        assert seen("alice") == (GATED, True, GATED)
        assert seen("bob") == (set(), False, set())
        _give(config)
        assert seen("bob") == (GATED, True, GATED)
        # And no skill that is an admin's.
        assert "tasks" not in user_skill_names(config, "bob", index, count_user_disabled=True)

    @pytest.mark.parametrize("value", ["deploy", "false", "[develop]"])
    def test_a_name_that_is_no_permission_withholds_the_skill_from_everyone(self, config, tmp_path, value):
        (tmp_path / "skills" / "mine").mkdir(parents=True)
        (tmp_path / "skills" / "mine" / "skill.md").write_text(
            f"---\nname: mine\ndescription: x\nrequires_permission: {value}\n---\n# Mine\n")
        _give(config)
        loaded = load_skill_index(tmp_path / "skills")
        for user_id in ("alice", "bob"):
            assert "mine" in effective_disabled_skills(config, user_id, loaded)

    async def test_the_skills_command(self, config):
        async def ask(user_id, args=""):
            from istota import commands

            ctx = SimpleNamespace(config=config, user_id=user_id, args=args)
            return await commands.cmd_skills(ctx)

        assert "**code_review**" in await ask("alice")
        listed = await ask("bob")
        assert "code_review" not in listed and "**developer**" not in listed
        detail = await ask("bob", "code_review")
        assert "not available to you" in detail and "`develop` permission" in detail
        _give(config)
        assert "**code_review**" in await ask("bob")

    def test_doctors_view_of_the_install_asks_about_nobody(self, config, index):
        config.admin_users = {"alice"}
        assert not GATED & effective_disabled_skills(config, "", index, include_permissions=False)
        assert GATED <= effective_disabled_skills(config, "", index)


class TestTheGiteaSkill:
    """Offered only where there is a Gitea or Forgejo server to use."""

    @staticmethod
    def _connect(config, user_id, forge="gitea", kind="user"):
        """A row that cannot be opened: the menu must not try to."""
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO forge_accounts (owner_kind, owner_id, name, sealed, updated_by) "
                "VALUES (?, ?, ?, 'not a sealed value', 'test')", (kind, user_id, forge))

    @staticmethod
    def _offered(config, index, user_id):
        disabled = effective_disabled_skills(config, user_id, index)
        menu = eligible_skill_names(
            index, set(), is_admin=config.is_admin(user_id), disabled_skills=disabled)
        picker = user_skill_names(config, user_id, index, count_user_disabled=True)
        assert ("gitea" in menu) == ("gitea" in picker)
        return "gitea" in menu

    def test_an_account_of_the_users_own_offers_it(self, config, index, monkeypatch, caplog):
        monkeypatch.delenv("ISTOTA_SECRET_KEY", raising=False)
        monkeypatch.setattr(forge_accounts.store, "unseal", lambda *a, **k: pytest.fail("a secret was opened"))
        _give(config)
        assert not self._offered(config, index, "alice")
        # Another forge's account, somebody else's, and a group of the same name.
        self._connect(config, "alice", "gitlab")
        self._connect(config, "bob")
        self._connect(config, "alice", kind="group")
        assert not self._offered(config, index, "alice")
        assert self._offered(config, index, "bob")
        self._connect(config, "alice")
        assert self._offered(config, index, "alice")
        assert caplog.text == ""

    def test_the_operators_address_offers_it_to_all_who_may_develop(self, config, index):
        config.developer.gitea_url = "https://git.example.com"
        assert self._offered(config, index, "alice")
        assert not self._offered(config, index, "bob")
        _give(config)
        assert self._offered(config, index, "bob")

    def test_neither_shows_it_without_the_permission(self, config, index):
        config.developer.gitea_url = "https://git.example.com"
        self._connect(config, "bob")
        assert not self._offered(config, index, "bob")
        config.disabled_skills = ["gitea"]
        assert not self._offered(config, index, "alice")

    def test_a_database_that_cannot_answer_does_not_offer_it(self, config, index, caplog):
        with db.get_db(config.db_path) as conn:
            conn.execute("DROP TABLE forge_accounts")
        assert not self._offered(config, index, "alice")
        assert "OperationalError" in caplog.text
        config.db_path = config.db_path.parent / "none.db"
        assert not self._offered(config, index, "alice")
        assert not config.db_path.exists()


# --- the CLI and the settings plan ------------------------------------------


@pytest.fixture
def install(config, tmp_path, monkeypatch):
    (tmp_path / "admins").write_text("alice\n")
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "admins"))
    path = tmp_path / "config.toml"
    path.write_text(toml_write.dumps({
        "db_path": str(config.db_path), "temp_dir": str(tmp_path / "temp"),
        "workspace_path": str(tmp_path / "workspace"),
        "default_briefings": [], "briefings": {"shared_blocks": []},
    }))
    config.config_path = path
    return config


@pytest.fixture
def signalled(monkeypatch):
    pids = []
    from istota.groups import rooms

    monkeypatch.setattr(rooms, "signal_stopped_tasks", pids.extend)
    return pids


def _cli(install, monkeypatch, *arguments):
    monkeypatch.setattr("sys.argv", ["istota", "-c", str(install.config_path), *map(str, arguments)])
    try:
        cli.main()
    except SystemExit as exc:
        return exc.code or 0
    return 0


class TestTheCli:
    def test_ensure_gives_and_takes(self, install, monkeypatch, capsys, signalled):
        assert _cli(install, monkeypatch, "user", "ensure", "--name", "bob", "--grant", "develop") == 0
        out = capsys.readouterr().out
        assert "permissions: develop" in out and "STATE: updated" in out
        assert _held(install) == ["develop"]
        with db.get_db(install.db_path) as conn:
            assert conn.execute("SELECT granted_by FROM permissions").fetchone()[0] == "cli"
        # Again changes nothing.
        _cli(install, monkeypatch, "user", "ensure", "--name", "bob", "--grant", "develop")
        assert "STATE: noop" in capsys.readouterr().out
        _cli(install, monkeypatch, "user", "show", "--name", "bob")
        assert json.loads(capsys.readouterr().out)["permissions"] == ["develop"]

        ids = _running(install)
        assert _cli(install, monkeypatch, "user", "ensure", "--name", "bob", "--revoke", "develop") == 0
        out = capsys.readouterr().out
        assert "STATE: updated" in out and "permissions:" not in out
        assert _held(install) == []
        assert _stopped(install, ids)[0] is True
        assert signalled == [4242]

    def test_a_refused_call_writes_nothing(self, install, monkeypatch, capsys):
        for flags in (["--grant", "deploy"], ["--grant", "develop", "--revoke", "develop"],
                      ["--seed", "--grant", "develop"]):
            assert _cli(install, monkeypatch, "user", "ensure", "--name", "bob", "--tz", "Europe/Paris", *flags) != 0
        capsys.readouterr()
        assert _held(install) == []
        assert user_profiles.get_profile(install.db_path, "bob").timezone == ""


class TestTheSettingsPlan:
    def _apply(self, install, wanted, **options):
        context = engine.Context(install.config_path)
        plan = parse_plan({"users": {"bob": wanted}})
        operations = engine.build_plan(plan, context, engine.Options(**options))
        return engine.execute_plan(operations, context)

    def test_a_snapshot_carries_it_to_another_install(self, install, monkeypatch, capsys, tmp_path):
        _give(install)
        capsys.readouterr()
        assert _cli(install, monkeypatch, "snapshot", "--user", "bob", "--user", "alice", "--format", "json") == 0
        taken = json.loads(capsys.readouterr().out)
        assert taken["users"]["bob"]["permissions"] == ["develop"]
        assert taken["users"]["alice"]["permissions"] == []
        with db.get_db(install.db_path) as conn:
            permissions.revoke(conn, "user", "bob", "develop")
        plan = tmp_path / "plan.json"
        plan.write_text(json.dumps({"users": {"bob": {"permissions": taken["users"]["bob"]["permissions"]}}}))
        assert _cli(install, monkeypatch, "apply", "-f", plan, "--format", "json") == 2
        assert _held(install) == ["develop"]
        capsys.readouterr()
        assert _cli(install, monkeypatch, "apply", "-f", plan, "--format", "json") == 0

    def test_a_dry_run_reports_and_writes_nothing(self, install):
        result = self._apply(install, {"permissions": ["develop"]}, dry_run=True)
        operation, = result.operations
        assert (operation.section, operation.identity, operation.action) == ("permissions", "develop", "create")
        assert _held(install) == [] and result.exit_code == 2

    def test_the_list_is_the_whole_set_and_an_absent_one_changes_nothing(self, install, signalled):
        _give(install)
        ids = _running(install)
        assert self._apply(install, {"profile": {}}).exit_code == 0
        assert _held(install) == ["develop"]
        result = self._apply(install, {"permissions": []})
        assert not result.errors and [op.action for op in result.operations] == ["delete"]
        assert _held(install) == []
        assert _stopped(install, ids)[0] is True
        assert signalled == [4242]

    def test_a_failed_write_signals_nobody(self, install, signalled):
        _give(install)
        _running(install)
        with patch.object(permissions, "set_for_user", side_effect=sqlite3.OperationalError("locked")):
            assert self._apply(install, {"permissions": []}).errors
        assert _held(install) == ["develop"] and signalled == []

    @pytest.mark.parametrize("value", [["deploy"], ["develop", "develop"], "develop", [1]])
    def test_a_wrong_list_is_refused(self, value):
        with pytest.raises(SchemaError):
            parse_plan({"users": {"bob": {"permissions": value}}})
