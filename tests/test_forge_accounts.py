"""A user's own Git accounts: what may be saved, what is read back, and the overlay
that puts them in the place of the operator's `[developer]` account."""

import ast
import dataclasses
import itertools
import json
import logging
import sqlite3
from pathlib import Path

import pytest

from istota import db, user_profiles
from istota.config import Config, DeveloperConfig, SiteConfig, UserConfig
from istota.credentials import forge_accounts, store
from istota.credentials.forge_accounts import (
    CONNECTABLE,
    CommitIdentity,
    ForgeAccount,
    ForgeAccountError,
    commit_identity,
    delete_account,
    delete_identity,
    load_accounts,
    save_account,
    save_identity,
    with_forge_accounts,
)
from istota.maintenance import removal_archive
from istota.sandbox import service_http
from istota.sandbox.developer_scope import Owner

KEY = "deadbeef" * 8
OTHER_KEY = "0badcafe" * 8
TOKEN = "submitted-token-value"
BOB = Owner("user", "bob")

#: What `getaddrinfo` would answer. A name not here does not resolve.
ADDRESSES = {
    "gitlab.com": ["93.184.216.34"],
    "github.com": ["93.184.216.35"],
    "git.example.com": ["93.184.216.36"],
    "git.lan": ["192.168.1.20"],
    "forge.internal": ["10.0.0.7"],
}

FIELDS = {
    "url": "https://git.example.com", "token": TOKEN, "username": "bob-bot",
    "default_owner": "team/tools", "reviewer": "carla",
}


@pytest.fixture(autouse=True)
def _key_and_names(monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)
    monkeypatch.setattr(service_http, "_resolver", lambda: lambda host, port: ADDRESSES.get(host, []))


@pytest.fixture
def config(tmp_path):
    (tmp_path / "state").mkdir()
    cfg = Config(
        db_path=tmp_path / "state" / "istota.db", temp_dir=tmp_path / "temp",
        admin_users={"alice"}, users={"alice": UserConfig(), "bob": UserConfig()},
        site=SiteConfig(hostname="istota.example.com"),
        developer=DeveloperConfig(
            enabled=True, repos_dir=str(tmp_path / "repos"),
            gitlab_url="https://forge.internal", gitlab_token="operator-gitlab-token",
            gitlab_username="operator-lab", gitlab_default_namespace="operator-ns",
            gitlab_reviewer="operator-lab-reviewer", gitlab_reviewer_id="4242",
            github_url="https://github.com", github_token="operator-github-token",
            github_username="operator-hub", github_default_owner="operator-org",
            github_reviewer="operator-hub-reviewer",
            # A file cannot set these four, so only a hand-made config has them.
            gitea_token="operator-tea-token", gitea_username="operator-tea",
            gitea_default_owner="operator-team", gitea_reviewer="operator-tea-reviewer",
            author_credit="Co-Authored-By: Istota",
        ),
    )
    db.init_db(cfg.db_path)
    for user in ("alice", "bob"):
        user_profiles.ensure_profile(cfg.db_path, user)
    return cfg


def _save(config, forge="gitlab", owner=BOB, **changes):
    fields = {**FIELDS, **changes}
    with db.get_db(config.db_path) as conn:
        save_account(conn, config, owner, forge, fields, actor="bob")


def _rows(config):
    with db.get_db(config.db_path) as conn:
        return [tuple(row) for row in conn.execute(
            "SELECT owner_kind, owner_id, name, updated_by FROM forge_accounts ORDER BY 1, 2, 3")]


def _refused(config, **kwargs):
    with pytest.raises(ForgeAccountError) as caught:
        _save(config, **kwargs)
    return caught.value


class TestStorage:
    def test_what_is_saved_is_read_back_whole(self, config):
        _save(config)
        assert load_accounts(config, BOB) == {"gitlab": ForgeAccount(
            forge="gitlab", url="https://git.example.com", token=TOKEN, username="bob-bot",
            default_owner="team/tools", reviewer="carla",
        )}
        assert _rows(config) == [("user", "bob", "gitlab", "bob")]

    def test_an_owner_has_their_own_rows_and_a_group_is_not_the_user_of_its_name(self, config):
        _save(config)
        assert load_accounts(config, Owner("user", "alice")) == {}
        assert load_accounts(config, Owner("group", "bob")) == {}
        _save(config, owner=Owner("group", "bob"), username="team-bot")
        assert load_accounts(config, BOB)["gitlab"].username == "bob-bot"
        assert load_accounts(config, Owner("group", "bob"))["gitlab"].username == "team-bot"

    def test_the_row_holds_no_value_in_the_clear(self, config):
        _save(config)
        with db.get_db(config.db_path) as conn:
            sealed, = conn.execute("SELECT sealed FROM forge_accounts").fetchone()
        assert not any(str(value) in sealed for value in FIELDS.values())
        assert json.loads(store.unseal(sealed)) == FIELDS

    def test_a_connection_is_read_inside_its_own_transaction(self, config):
        with db.get_db(config.db_path) as conn:
            save_account(conn, config, BOB, "github", FIELDS, actor="bob")
            assert conn.in_transaction
            assert set(load_accounts(config, BOB, connection=conn)) == {"github"}
            conn.rollback()
        assert load_accounts(config, BOB) == {}

    @pytest.mark.parametrize("sealed", [
        lambda: store.seal("not json"),
        lambda: store.seal("[]"),
        lambda: store.seal(json.dumps({**FIELDS, "token": ""})),
        lambda: store.seal(json.dumps({**FIELDS, "url": None})),
        lambda: "gAAAAAnothing",
    ])
    def test_a_row_that_cannot_be_read_is_there_and_has_nothing_in_it(self, config, caplog, sealed):
        _save(config)
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE forge_accounts SET sealed = ?", (sealed(),))
        with caplog.at_level(logging.WARNING):
            assert load_accounts(config, BOB) == {
                "gitlab": ForgeAccount("gitlab", "", "", readable=False)}
        warning, = [r.getMessage() for r in caplog.records if r.name == forge_accounts.__name__]
        assert "bob" in warning and "gitlab" in warning

    @pytest.mark.parametrize("key", [OTHER_KEY, "", "short"])
    def test_another_master_key_or_none_makes_it_unreadable(self, config, monkeypatch, key):
        _save(config)
        with db.get_db(config.db_path) as conn:
            save_identity(conn, BOB, "Bob", "bob@example.com", actor="bob")
        monkeypatch.setenv("ISTOTA_SECRET_KEY", key)
        assert load_accounts(config, BOB)["gitlab"].readable is False
        assert commit_identity(config, BOB) is None

    def test_a_database_error_is_no_account_and_an_error_in_the_log(self, config, caplog):
        _save(config)
        with db.get_db(config.db_path) as conn:
            conn.execute("DROP TABLE forge_accounts")
        with caplog.at_level(logging.ERROR, logger=forge_accounts.__name__):
            assert load_accounts(config, BOB) == {}
            assert commit_identity(config, BOB) is None
        assert len(caplog.records) == 2

    def test_a_missing_database_is_no_account_and_is_not_made(self, config):
        config.db_path = config.db_path.with_name("absent.db")
        assert load_accounts(config, BOB) == {}
        assert not config.db_path.exists()

    def test_a_row_of_a_forge_nobody_can_connect_is_left_out(self, config):
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO forge_accounts (owner_kind, owner_id, name, sealed, updated_by) "
                "VALUES ('user', 'bob', 'sourcehut', ?, 'bob')", (store.seal(json.dumps(FIELDS)),))
        assert load_accounts(config, BOB) == {}

    def test_deleting_takes_one_forge_also_an_unreadable_one(self, config, monkeypatch):
        _save(config)
        _save(config, "github", url="https://github.com")
        monkeypatch.setenv("ISTOTA_SECRET_KEY", OTHER_KEY)
        with db.get_db(config.db_path) as conn:
            assert delete_account(conn, config, BOB, "gitlab", actor="bob") is True
            assert delete_account(conn, config, BOB, "gitlab", actor="bob") is False
            assert delete_account(conn, config, Owner("user", "alice"), "github", actor="alice") is False
        assert [row[2] for row in _rows(config)] == ["github"]

    def test_an_owner_needs_an_id_and_a_known_kind(self, config):
        for owner in (Owner("user", ""), Owner("robot", "bob")):  # type: ignore[arg-type]
            with pytest.raises((ValueError, sqlite3.IntegrityError)):
                _save(config, owner=owner)
        assert _rows(config) == []

    def test_no_master_key_is_said_and_nothing_is_written(self, config, monkeypatch):
        for key in ("", "short"):
            monkeypatch.setenv("ISTOTA_SECRET_KEY", key)
            with pytest.raises(store.SecretKeyMissingError):
                _save(config)
            # Not "enter the token again", which would not help.
            with pytest.raises(store.SecretKeyMissingError):
                _save(config, token=None)
        assert _rows(config) == []


class TestKeepingTheToken:
    @pytest.mark.parametrize("url", ["https://git.example.com", "https://GIT.example.com:443/"])
    def test_an_edit_without_a_token_keeps_it_at_the_same_address(self, config, url):
        _save(config)
        _save(config, url=url, token=None, reviewer="dora")
        account = load_accounts(config, BOB)["gitlab"]
        assert (account.token, account.reviewer) == (TOKEN, "dora")
        with db.get_db(config.db_path) as conn:
            save_account(conn, config, BOB, "gitlab", {"url": url}, actor="bob")
        account = load_accounts(config, BOB)["gitlab"]
        assert (account.token, account.username, account.reviewer) == (TOKEN, "", "")

    @pytest.mark.parametrize("url", [
        "https://gitlab.com", "https://git.example.com:8443", "https://git.example.com/forge",
    ])
    def test_a_new_address_needs_the_token_again(self, config, url):
        _save(config)
        error = _refused(config, url=url, token=None)
        assert (error.reason, error.field) == ("token_required", "token")
        assert load_accounts(config, BOB)["gitlab"].url == "https://git.example.com"
        _save(config, url=url, token="another-token")
        assert load_accounts(config, BOB)["gitlab"].url == url

    def test_a_first_save_and_an_unreadable_row_need_one_too(self, config, monkeypatch):
        assert _refused(config, token=None).reason == "token_required"
        _save(config)
        monkeypatch.setenv("ISTOTA_SECRET_KEY", OTHER_KEY)
        assert _refused(config, token=None).reason == "token_required"
        _save(config)
        assert load_accounts(config, BOB)["gitlab"].readable

    def test_the_other_forges_token_is_not_taken(self, config):
        _save(config)
        assert _refused(config, forge="github", url="https://github.com", token=None).reason == "token_required"


class TestTheAddress:
    def _url(self, config, url, forge="gitlab"):
        error = _refused(config, forge=forge, url=url)
        assert error.field == "url"
        assert _rows(config) == []
        return error

    @pytest.mark.parametrize("url", [
        None, "", 7, "git.example.com", "http://git.example.com", "ssh://git@git.example.com",
        "https://", "https://bob:pw@git.example.com", "https://git.example.com/?a=b",
        "https://git.example.com/#top", "https://git.example.com:0", "https://git.example.com:99999",
        # Names the broker cannot bind a token to.
        "https://git_lab.example.com", "https://git.example.com.",
    ])
    def test_it_is_https_and_nothing_but_an_address(self, config, url):
        assert self._url(config, url).reason == "invalid"

    def test_it_is_stored_in_one_spelling(self, config):
        _save(config, url="  https://Git.Example.com:443/forge/  ")
        assert load_accounts(config, BOB)["gitlab"].url == "https://git.example.com/forge"

    @pytest.mark.parametrize("url", ["https://istota.example.com", "https://ISTOTA.example.com:8443/git"])
    def test_it_is_not_istota_itself(self, config, url):
        assert self._url(config, url).reason == "own_host"

    @pytest.mark.parametrize("url", ["https://git.lan", "https://192.168.1.20:8443", "https://[::1]"])
    def test_a_private_address_needs_the_operators_grant(self, config, url):
        error = self._url(config, url)
        host = url.removeprefix("https://").removesuffix(":8443").strip("[]")
        assert error.reason == "private_address"
        assert f'"{host}" = ["developer"]' in str(error)
        config.developer.private_hosts = [host]
        _save(config, url=url)
        assert load_accounts(config, BOB)["gitlab"].url == url

    def test_another_consumers_grant_is_not_enough(self, config):
        config.private_hosts = {"git.lan": ["bookmarks"]}
        config.bookmarks.private_hosts = ["git.lan"]
        assert self._url(config, "https://git.lan").reason == "private_address"

    def test_the_operators_own_forge_needs_no_grant_for_that_forge_alone(self, config):
        # Gitea has no address of the operator's here, which grants nothing.
        for forge in ("github", "gitea"):
            assert self._url(config, "https://forge.internal", forge=forge).reason == "private_address"
        # Any other port would open that one to the task's shell.
        assert self._url(config, "https://forge.internal:5432").reason == "private_address"
        _save(config, url="https://forge.internal:443/git")
        assert load_accounts(config, BOB)["gitlab"].url == "https://forge.internal/git"

    def test_a_name_that_does_not_resolve_is_taken(self, config):
        _save(config, url="https://down.example.com")
        assert load_accounts(config, BOB)["gitlab"].url == "https://down.example.com"

    @pytest.mark.parametrize("first, second", list(itertools.permutations(CONNECTABLE, 2)))
    def test_two_forges_cannot_share_a_server(self, config, first, second):
        _save(config, first, url="https://git.example.com/one")
        error = _refused(config, forge=second, url="https://git.example.com:443/two")
        assert (error.reason, error.field) == ("host_taken", "url")
        _save(config, second, url="https://git.example.com:8443")
        # One's own row is not another forge, and another owner's is not one's own.
        _save(config, first, url="https://git.example.com/other")
        _save(config, second, owner=Owner("user", "alice"))


class TestTheOtherFields:
    @pytest.mark.parametrize("token", ["", "with space", "line\nbreak", "tab\t", "żółty", "x" * 1025, 12, ["a"]])
    def test_a_token_is_printable_ascii(self, config, token):
        error = _refused(config, token=token)
        assert (error.reason, error.field) == ("invalid", "token")

    def test_the_longest_token_is_kept(self, config):
        _save(config, token="~" * 1024)
        assert load_accounts(config, BOB)["gitlab"].token == "~" * 1024

    @pytest.mark.parametrize("field", ["username", "default_owner", "reviewer"])
    @pytest.mark.parametrize("value", ["a b", "a;id", "$(id)", "a\n", "é", "a" * 256, 5])
    def test_a_name_is_plain(self, config, field, value):
        error = _refused(config, **{field: value})
        assert (error.reason, error.field) == ("invalid", field)

    def test_the_names_are_optional(self, config):
        _save(config, username="", default_owner=None, reviewer="a" * 255)
        account = load_accounts(config, BOB)["gitlab"]
        assert (account.username, account.default_owner, account.reviewer) == ("", "", "a" * 255)

    def test_a_gitlab_reviewer_is_not_a_user_id(self, config):
        assert _refused(config, reviewer="12345").field == "reviewer"
        _save(config, "github", url="https://github.com", reviewer="12345")

    def test_only_known_fields_and_forges(self, config):
        assert _refused(config, surprise=TOKEN).reason == "unknown_field"
        for forge in ("sourcehut", "commit_identity", ""):
            assert _refused(config, forge=forge).reason == "unknown_forge"
            with db.get_db(config.db_path) as conn, pytest.raises(ForgeAccountError):
                delete_account(conn, config, BOB, forge, actor="bob")


class TestTheCommitIdentity:
    def test_it_is_saved_read_and_deleted(self, config):
        assert commit_identity(config, BOB) is None
        with db.get_db(config.db_path) as conn:
            save_identity(conn, BOB, " Bób O'Neil ", " Bob@Example.com ", actor="bob")
        assert commit_identity(config, BOB) == CommitIdentity("Bób O'Neil", "Bob@Example.com")
        assert commit_identity(config, Owner("user", "alice")) is None
        assert load_accounts(config, BOB) == {}
        with db.get_db(config.db_path) as conn:
            assert commit_identity(config, BOB, connection=conn).name == "Bób O'Neil"
            assert delete_identity(conn, BOB) is True
            assert delete_identity(conn, BOB) is False
        assert commit_identity(config, BOB) is None

    @pytest.mark.parametrize("name", [
        "", " ", None, "a" * 101, "Bob <b>", "Bob\nCo", "Bob\x85Co", "Bob\u2028Co", "Bob\ud800", "...",
    ])
    def test_a_name_git_takes(self, config, name):
        with db.get_db(config.db_path) as conn, pytest.raises(ForgeAccountError) as caught:
            save_identity(conn, BOB, name, "bob@example.com", actor="bob")
        assert caught.value.field == "name"

    @pytest.mark.parametrize("email", [
        "", None, "bob", "bob@localhost", "Bob <bob@example.com>", "bob@example.com, carla@example.com",
        "bob@example.com\nx", "mailto:bob@example.com", "bób@example.com",
    ])
    def test_one_email_address(self, config, email):
        with db.get_db(config.db_path) as conn, pytest.raises(ForgeAccountError) as caught:
            save_identity(conn, BOB, "Bob", email, actor="bob")
        assert caught.value.field == "email"


#: Every key of `[developer]` that belongs to the operator's own account.
OPERATOR_ACCOUNT = (
    "gitlab_token", "gitlab_username", "gitlab_default_namespace", "gitlab_reviewer",
    "gitlab_reviewer_id", "github_token", "github_username", "github_default_owner", "github_reviewer",
    "gitea_token", "gitea_username", "gitea_default_owner", "gitea_reviewer",
)

_STATES = {
    "missing": lambda forge: None,
    "unreadable": lambda forge: ForgeAccount(forge, "", "", readable=False),
    # A caller that filled one in anyway.
    "unreadable, with values": lambda forge: ForgeAccount(
        forge, "https://mine.example.com", "mine", "mine", "mine", "mine", readable=False),
    "whole": lambda forge: ForgeAccount(
        forge, f"https://{forge}.example.com", f"{forge}-mine", "mine-user", "mine-owner", "mine-reviewer"),
    "token alone": lambda forge: ForgeAccount(forge, f"https://{forge}.example.com", f"{forge}-mine"),
}


class TestTheOverlay:
    @pytest.mark.parametrize("gitlab, github, gitea", list(itertools.product(_STATES, repeat=3)))
    def test_nothing_of_the_operators_account_survives_and_the_addresses_do(
        self, config, gitlab, github, gitea,
    ):
        states = {"gitlab": gitlab, "github": github, "gitea": gitea}
        accounts = {forge: made for forge, state in states.items() if (made := _STATES[state](forge))}
        before = dataclasses.asdict(config.developer)
        overlaid = with_forge_accounts(config, accounts)

        after = dataclasses.asdict(overlaid.developer)
        assert all(before[key] for key in OPERATOR_ACCOUNT)
        for key in OPERATOR_ACCOUNT:
            assert after[key] != before[key], key
        for forge, state in states.items():
            owner_key = "gitlab_default_namespace" if forge == "gitlab" else f"{forge}_default_owner"
            read = tuple(after[key] for key in (
                f"{forge}_url", f"{forge}_token", f"{forge}_username", owner_key, f"{forge}_reviewer"))
            assert read == {
                "whole": (f"https://{forge}.example.com", f"{forge}-mine", "mine-user", "mine-owner", "mine-reviewer"),
                "token alone": (f"https://{forge}.example.com", f"{forge}-mine", "", "", ""),
            }.get(state, (before[f"{forge}_url"], "", "", "", ""))
            assert f"{forge}-mine" not in repr(overlaid.developer)
        # The rest is the operator's, and the config passed in is not changed.
        changed = {*OPERATOR_ACCOUNT, "gitlab_url", "github_url", "gitea_url"}
        assert {k: v for k, v in after.items() if k not in changed} == {
            k: v for k, v in before.items() if k not in changed}
        assert dataclasses.asdict(config.developer) == before
        assert overlaid.users is config.users and overlaid.db_path == config.db_path

    def test_every_account_field_of_the_section_is_covered(self):
        """A new `[developer]` key for an account has to be blanked too."""
        named = {field.name for field in dataclasses.fields(DeveloperConfig) if field.name.endswith((
            "_token", "_username", "_reviewer", "_reviewer_id", "_default_owner", "_default_namespace"))}
        assert named == set(OPERATOR_ACCOUNT)

    def test_a_loaded_account_goes_through_it(self, config):
        _save(config)
        developer = with_forge_accounts(config, load_accounts(config, BOB)).developer
        assert (developer.gitlab_url, developer.gitlab_token) == ("https://git.example.com", TOKEN)
        assert (developer.github_url, developer.github_token) == ("https://github.com", "")


class TestNoTokenLeaves:
    """A submitted token is in no exception, log line or `repr`."""

    @pytest.fixture
    def seen(self):
        class Keep(logging.Handler):
            def emit(self, record):
                texts.append(self.format(record) + repr(record.args))

        texts, handler, root = [], Keep(), logging.getLogger()
        level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            yield texts
        finally:
            root.removeHandler(handler)
            root.setLevel(level)
        assert texts
        assert not [text for text in texts if TOKEN in text]

    def _fails(self, seen, config, **changes):
        with pytest.raises(Exception) as caught:
            _save(config, **changes)
        error = caught.value
        seen += [str(error), repr(error), repr(vars(error))]
        while error := error.__cause__:
            seen.append(repr(error))

    def test_when_a_save_is_refused(self, config, seen):
        for changes in (
            {"url": "http://git.example.com"}, {"url": TOKEN}, {"url": f"https://bob:{TOKEN}@git.example.com"},
            {"url": f"https://git.example.com/?private_token={TOKEN}"}, {"url": "https://git.lan"},
            {"url": f"https://git.example.com:{TOKEN}"},
            {"token": f"{TOKEN} "}, {"token": [TOKEN]}, {"username": f"{TOKEN}!"}, {TOKEN: "x"},
            {"reviewer": f" {TOKEN}"}, {"forge": TOKEN},
        ):
            self._fails(seen, config, **changes)

    def test_when_the_write_fails(self, config, seen):
        with db.get_db(config.db_path) as conn:
            conn.execute("CREATE TRIGGER refuse BEFORE INSERT ON forge_accounts "
                         "BEGIN SELECT RAISE(ABORT, 'refused'); END")
        self._fails(seen, config)

    def test_when_it_works(self, config, seen):
        _save(config)
        accounts = load_accounts(config, BOB)
        overlaid = with_forge_accounts(config, accounts)
        assert overlaid.developer.gitlab_token == TOKEN
        seen += [repr(accounts), str(accounts["gitlab"]), repr(overlaid.developer), repr(overlaid)]
        with db.get_db(config.db_path) as conn:
            delete_account(conn, config, BOB, "gitlab", actor="bob")

    def test_when_the_row_is_broken(self, config, seen):
        _save(config)
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE forge_accounts SET sealed = ?", (store.seal(TOKEN),))
        load_accounts(config, BOB)


def test_removing_the_account_deletes_the_rows_and_archives_none(config):
    _save(config)
    with db.get_db(config.db_path) as conn:
        save_identity(conn, BOB, "Bob", "bob@example.com", actor="bob")
    _save(config, owner=Owner("user", "alice"))
    _save(config, owner=Owner("group", "bob"))

    report = removal_archive.remove_user(config, "bob")
    assert report.complete, report.problems

    assert [row[:3] for row in _rows(config)] == [("group", "bob", "gitlab"), ("user", "alice", "gitlab")]
    manifest = json.loads((report.archive / "manifest.json").read_text())
    assert manifest["steps"]["forge_accounts"] == {"commit_identity": 1, "gitlab": 1}
    for path in report.archive.rglob("*"):
        if path.is_file():
            content = path.read_bytes()
            assert TOKEN.encode() not in content and b"gAAAAA" not in content, path.name


TOKEN_READERS = {
    # The operator's account: whether it has a token, and the copy the import makes.
    "credentials/forge_accounts.py:operator_tokens",
    "credentials/forge_accounts.py:_operator_account",
    # Each is handed a config that `with_forge_accounts` made for the task's user.
    "credentials/broker/bindings.py:forge_bindings",
    "skills/developer/__init__.py:setup_env",
    # It makes the overlay itself, for the devbox's user, and answers from it.
    "devbox/proxy.py:_context",
    "devbox/proxy.py:providers",
    "devbox/proxy.py:handle_git_credential",
    "devbox/proxy.py:handle_forge_token",
    # An operator's answers on their way into the secret files, in setup's process.
    "setup_wizard.py:collect_container_answers",
    "setup_wizard.py:container_secret_values",
}


def _token_reads(source):
    """The functions that read a ``<forge>_token`` off some object, by attribute or by name."""
    names = {f"{forge}_token" for forge in CONNECTABLE}

    def reads(node):
        if isinstance(node, ast.Attribute):
            return isinstance(node.ctx, ast.Load) and node.attr in names
        if not (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "getattr"):
            return False
        name = node.args[1]
        if isinstance(name, ast.BinOp):
            name = name.right
        if isinstance(name, ast.JoinedStr):
            name = name.values[-1]
        return isinstance(name, ast.Constant) and (name.value in names or name.value == "_token")

    def walk(node, function):
        for child in ast.iter_child_nodes(node):
            inside = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
            if reads(child):
                yield inside
            yield from walk(child, inside)

    return set(walk(ast.parse(source), "<module>"))


def test_nothing_new_reads_a_forge_token():
    """No task, broker or web request may read the operator's token (spec: forge-accounts)."""
    src = Path(__file__).resolve().parent.parent / "src" / "istota"
    found = {f"{path.relative_to(src)}:{name}"
             for path in src.rglob("*.py") for name in _token_reads(path.read_text(encoding="utf-8"))}
    assert found == TOKEN_READERS


@pytest.mark.parametrize("read", [
    "config.developer.gitlab_token", 'getattr(dev, "github_token", "")',
    'getattr(dev, forge + "_token")', 'getattr(dev, f"{forge}_token")',
])
def test_the_source_test_sees_a_read(read):
    assert _token_reads(f"def f(config, dev, forge):\n    return {read}\n") == {"f"}
