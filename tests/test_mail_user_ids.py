"""User ids whose bare address belongs to somebody else in catch-all mode.

`{user_id}@` is the user's own address there, except where the name is the
bot's or one the mail server answers. A new user may not take such an id, on
any path that creates one. A user who has it already stays, keeps the plus
address, and is named to whoever turns the mode on.
"""

import asyncio
import io
import json
import tomllib
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from istota import apply, cli, db, setup_wizard, user_profiles
from istota.config import Config, EmailConfig, UserConfig, load_config
from istota.config_editor import edits
from istota.config_editor.check import run_check
from istota.lib import toml_write
from istota.mail import aliases
from istota.mail.ownership import taken_user_ids_warning, user_id_refusal
from istota.mail.support import per_user_address
from istota.settings_plan import engine
from istota.settings_plan.schema import parse_plan
from tests.test_cli_user_ensure import _FakeArgs
from tests.test_setup_container import _args
from tests.test_web_app import _patch_app

EMAIL = {
    "enabled": True, "bot_email": "istota@bot.example.com", "catchall_domain": True,
    "confirm_sender_match": "gate",
}
TAKEN = ["istota", "abuse"]


def _email(**overrides):
    return EmailConfig(**{**EMAIL, **overrides})


@pytest.fixture
def config(db_path):
    config = Config(db_path=db_path, email=_email())
    config.site.hostname = "bot.example.com"
    config.web.auth = ["email", "nextcloud"]
    return config


@pytest.fixture
def install(db_path, tmp_path):
    """A stored config with the flag on, beside its database."""
    path = tmp_path / "config.toml"
    path.write_text(toml_write.dumps({"db_path": str(db_path), "email": EMAIL}))
    return path


def _document(path):
    return tomllib.loads(path.read_text())


def _stored(config):
    return set(user_profiles.list_profiles(config.db_path))


class TestTheRule:
    @pytest.mark.parametrize("user_id", [*TAKEN, "ISTOTA", "Mailer-Daemon"])
    def test_the_bots_name_and_a_reserved_one_are_refused(self, user_id):
        assert f"{user_id.lower()}@bot.example.com" in user_id_refusal(_email(), user_id)
        assert user_id_refusal(_email(catchall_domain=False), user_id) is None

    @pytest.mark.parametrize("user_id", ["alice", "DOMAIN\\alice", "istota+x", "istota2"])
    def test_no_other_id_is(self, user_id):
        assert user_id_refusal(_email(), user_id) is None

    def test_the_warning_names_who_has_one(self):
        warning = taken_user_ids_warning(_email(), ["bob", "istota", "Abuse"])
        assert "'Abuse', 'istota'" in warning and "bob" not in warning
        assert taken_user_ids_warning(_email(), ["bob"]) is None
        assert taken_user_ids_warning(_email(catchall_domain=False), ["abuse"]) is None


class TestCreatingOne:
    @pytest.mark.parametrize("user_id", TAKEN)
    def test_user_ensure(self, config, monkeypatch, capsys, user_id):
        monkeypatch.setattr(cli, "load_config", lambda *a: config)
        with pytest.raises(SystemExit) as stopped:
            cli.cmd_user_ensure(_FakeArgs(name=user_id))
        assert stopped.value.code == 1
        assert f"{user_id}@bot.example.com" in capsys.readouterr().err
        assert _stored(config) == set()

    def test_user_ensure_still_edits_one_who_exists(self, config, monkeypatch):
        user_profiles.ensure_profile(config.db_path, "abuse")
        config.users["abuse"] = UserConfig()
        monkeypatch.setattr(cli, "load_config", lambda *a: config)
        cli.cmd_user_ensure(_FakeArgs(name="abuse", display_name="Desk"))
        assert user_profiles.get_profile(config.db_path, "abuse").display_name == "Desk"

    @pytest.mark.parametrize("user_id", TAKEN)
    def test_auth_add_create_user(self, config, monkeypatch, capsys, user_id):
        monkeypatch.setattr(cli, "load_config", lambda *a: config)
        monkeypatch.setattr(cli, "setup_logging", lambda *a, **kw: None)
        monkeypatch.setattr("sys.stdin", io.StringIO())
        monkeypatch.setattr(
            "sys.argv", ["istota", "auth", "add", user_id, "--email", "new@example.com", "--create-user"])
        with pytest.raises(SystemExit) as stopped:
            cli.main()
        assert stopped.value.code == 1
        assert "catchall_domain" in capsys.readouterr().err
        assert _stored(config) == set()

    @pytest.mark.parametrize("user_id, created", [("istota", False), ("alice", True)])
    async def test_the_first_nextcloud_sign_in(self, config, user_id, created):
        """An install with no user takes whoever signs in, the bot's own account too."""
        app = _patch_app(config)
        import istota.webui.app as mod
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": user_id})
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://example.com") as client:
            answer = await client.get("/istota/callback", follow_redirects=False)
        assert ("user_not_configured" in answer.headers["location"]) is not created
        assert _stored(config) == ({user_id} if created else set())

    @pytest.mark.parametrize("section", ["profile", "resources"])
    def test_a_settings_plan(self, config, install, section):
        value = {"profile": {"display_name": "Desk"}, "resources": []}[section]

        def build():
            plan = parse_plan({"users": {"abuse": {section: value}}})
            return engine.build_plan(plan, engine.Context(install), engine.Options())

        with pytest.raises(engine.ExecutionError, match="user_id_is_a_mail_address") as refused:
            build()
        assert refused.value.path == ["users", "abuse"]
        user_profiles.ensure_profile(config.db_path, "abuse")
        build()

    def test_a_plan_that_turns_the_mode_on_too(self, config, install):
        install.write_text(toml_write.dumps({"db_path": str(config.db_path)}))
        document = {"db_path": str(config.db_path), "email": EMAIL}
        plan = parse_plan({"config": document, "users": {"abuse": {"profile": {"display_name": "Desk"}}}})
        with pytest.raises(engine.ExecutionError, match="user_id_is_a_mail_address"):
            engine.build_plan(plan, engine.Context(install), engine.Options())

    def test_setup_run_again_for_another_first_admin(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "not-a-real-key")
        setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None)
        path = tmp_path / "data" / "config" / "config.toml"
        document = _document(path)
        document["email"] = EMAIL
        path.write_text(toml_write.dumps(document))

        def again(user):
            return setup_wizard.run_setup(
                _args(tmp_path, force=True, brain=None, user=user), out=lambda *_: None)

        with pytest.raises(setup_wizard.SetupError, match="abuse@bot.example.com"):
            again("abuse")
        assert again("bob") == 0

    def test_setup_run_again_keeps_the_admin_it_has(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "not-a-real-key")
        setup_wizard.run_setup(_args(tmp_path, user="abuse"), out=lambda *_: None)
        path = tmp_path / "data" / "config" / "config.toml"
        document = _document(path)
        document["email"] = EMAIL
        path.write_text(toml_write.dumps(document))
        assert setup_wizard.run_setup(
            _args(tmp_path, force=True, brain=None, user=None), out=lambda *_: None) == 0


class TestTurningItOnWithOnePresent:
    def _on(self, config, **extra):
        return {"db_path": str(config.db_path), "email": EMAIL, **extra}

    def test_the_load_takes_it_and_the_user_keeps_the_plus_address(self, config, install):
        user_profiles.ensure_profile(config.db_path, "abuse")
        loaded = load_config(install)
        assert loaded.email.catchall_domain and "abuse" in loaded.users
        assert per_user_address(loaded, "abuse") == "istota+abuse@bot.example.com"

    def test_apply_check_warns_and_names_them(self, config, tmp_path, capsys):
        for user_id in ("abuse", "istota", "bob"):
            user_profiles.ensure_profile(config.db_path, user_id)
        plan = tmp_path / "plan.toml"
        plan.write_text(toml_write.dumps({"config": self._on(config)}))
        assert apply.check(plan, as_json=True, out=print, err=print) == apply.EXIT_UNCHANGED
        problem, = json.loads(capsys.readouterr().out)["problems"]
        assert (problem["kind"], problem["path"]) == ("user_address", ["email", "catchall_domain"])
        assert "'abuse', 'istota'" in problem["message"] and "bob" not in problem["message"]

    def test_apply_does_too_and_writes_it(self, config, install, tmp_path, capsys):
        user_profiles.ensure_profile(config.db_path, "abuse")
        install.write_text(toml_write.dumps({"db_path": str(config.db_path)}))
        plan = tmp_path / "plan.toml"
        plan.write_text(toml_write.dumps({"config": self._on(config)}))
        lines = []
        assert apply.run(plan, install, dry_run=False, out=lines.append, err=lines.append) == apply.EXIT_CHANGED
        assert any("'abuse'" in line for line in lines)
        assert _document(install)["email"]["catchall_domain"] is True

    def test_the_admin_page_shows_it_beside_the_change(self, config):
        user_profiles.ensure_profile(config.db_path, "abuse")
        off = {key: value for key, value in EMAIL.items() if key != "catchall_domain"}
        current = toml_write.dumps({"db_path": str(config.db_path), "email": off})
        change = {"ops": [{"op": "set", "path": ["email", "catchall_domain"], "value": True}]}
        shown = asyncio.run(edits.preview(
            current, change, config=config, acting_admin="alice", run_check=run_check, environ={}))
        assert not shown.blocked, (shown.errors, shown.blocking)
        assert ["'abuse'" in warning["message"] for warning in shown.warnings] == [True]

    @pytest.mark.parametrize("document_users, plan_users", [({"abuse": {}}, ()), ({}, ("abuse",))])
    def test_one_the_document_would_create_is_refused(self, config, document_users, plan_users):
        document = self._on(config, users=document_users)
        refused = apply.collect(document, plan_users)
        assert [(p["kind"], p["path"]) for p in refused.blocking] == [("user_id", ["users", "abuse"])]
        user_profiles.ensure_profile(config.db_path, "abuse")
        allowed = apply.collect(document, plan_users)
        assert not allowed.blocking
        assert [p["kind"] for p in allowed.problems] == ["user_address"]

    @pytest.mark.parametrize("holder", ["user", "alias"])
    def test_a_shared_address_somebody_has_is_refused(self, config, holder):
        user_profiles.ensure_profile(config.db_path, "bob")
        with db.get_db(config.db_path) as conn:
            taken = aliases.mint_alias(conn, config, "bob", "shop").alias.split("@")[0]
        name = "bob" if holder == "user" else taken
        document = {**self._on(config), "email": {**EMAIL, "shared_address": name}}
        (problem,) = apply.collect(document).blocking
        assert (problem["kind"], problem["path"]) == ("discarded", ["email", "shared_address"])
        document["email"]["shared_address"] = "shared"
        assert not apply.collect(document).blocking

    def test_without_the_database_it_can_only_warn(self, config, tmp_path):
        document = {**self._on(config, users={"abuse": {}}), "db_path": str(tmp_path / "none.db")}
        result = apply.collect(document)
        assert [p["kind"] for p in result.problems] == ["user_address"]
        assert not (tmp_path / "none.db").exists()
