"""Whether a task may do development, and where: one value for every seam."""

import ast
from pathlib import Path
from unittest.mock import patch

import pytest

from istota import db, executor, permissions
from istota.config import (
    Config,
    CredentialBrokerConfig,
    DevboxConfig,
    DeveloperConfig,
    NetworkConfig,
    SecurityConfig,
)
from istota.rooms.site_rules import SiteRules
from istota.sandbox import task_env
from istota.sandbox.developer_scope import Owner, developer_scope, may_develop
from istota.sandbox.plan import SandboxProfile
from istota.skills._loader import load_skill_index

SRC = Path(__file__).resolve().parent.parent / "src" / "istota"


@pytest.fixture
def config(tmp_path):
    (tmp_path / "db").mkdir()
    (tmp_path / "repos").mkdir()
    return Config(
        db_path=tmp_path / "db" / "istota.db",
        temp_dir=tmp_path / "temp",
        workspace_path=tmp_path / "mount",
        admin_users={"alice"},
        developer=DeveloperConfig(
            enabled=True, repos_dir=str(tmp_path / "repos"), gitlab_token="fixture-token",
        ),
        security=SecurityConfig(
            sandbox_enabled=True, network=NetworkConfig(enabled=False),
            credential_broker=CredentialBrokerConfig(enabled=False, enforce_reveal=False),
        ),
        devbox=DevboxConfig(enabled=False),
    )


def _give_develop(config, user_id):
    db.init_db(config.db_path)
    with db.get_db(config.db_path) as conn:
        permissions.grant(conn, "user", user_id, "develop", by="alice")


class TestTheScope:
    def test_an_admin_has_their_own_tree(self, config):
        scope = developer_scope(config, None, "alice", frozenset())
        assert scope is not None
        assert scope.owner == Owner("user", "alice")
        assert scope.root == Path(config.developer.repos_dir) / "alice"

    def test_a_user_with_the_permission_has_their_own_tree(self, config):
        _give_develop(config, "bob")
        assert may_develop(config, None, "bob") is True
        scope = developer_scope(config, None, "bob", frozenset())
        assert scope is not None and scope.owner == Owner("user", "bob")
        assert scope.root == Path(config.developer.repos_dir) / "bob"
        assert developer_scope(config, None, "carla", frozenset()) is None
        config.developer.enabled = False
        assert may_develop(config, None, "bob") is False

    def test_a_user_without_it_has_none(self, config):
        assert may_develop(config, None, "bob") is False
        assert developer_scope(config, None, "bob", frozenset()) is None

    def test_a_withheld_developer_scope_leaves_none(self, config):
        assert developer_scope(config, None, "alice", frozenset({"developer"})) is None
        assert developer_scope(config, None, "alice", frozenset({"files"})) is not None

    @pytest.mark.parametrize("field, value", [("enabled", False), ("repos_dir", "")])
    def test_an_install_without_development_has_none(self, config, field, value):
        setattr(config.developer, field, value)
        assert developer_scope(config, None, "alice", frozenset()) is None

    @pytest.mark.parametrize("user_id", ["", ".", "..", "/etc", "a/b"])
    def test_a_user_id_that_names_no_tree_has_none(self, config, user_id):
        config.admin_users = {user_id}
        assert developer_scope(config, None, user_id, frozenset()) is None

    def test_a_link_at_the_users_name_has_none(self, config, tmp_path):
        (tmp_path / "elsewhere").mkdir()
        (Path(config.developer.repos_dir) / "alice").symlink_to(tmp_path / "elsewhere")
        assert developer_scope(config, None, "alice", frozenset()) is None


def _reach(config, tmp_path, user_id, withheld, selected=("developer",)):
    """What one task got at each seam, through the real builders."""
    user_temp = Path(config.temp_dir) / user_id
    user_temp.mkdir(parents=True)
    control = tmp_path / "control"
    control.mkdir()
    task = db.Task(id=1, prompt="p", user_id=user_id, source_type="talk", status="running")
    index = load_skill_index(Path("config/skills"), SRC / "skills")
    with (
        patch("istota.executor._bwrap_available", return_value=True),
        patch("istota.executor._bwrap_fd_bind_binary", return_value="/usr/bin/bwrap"),
    ):
        runtime = task_env.build_task_runtime(
            config, task, user_temp_dir=user_temp, control_dir=control, task_attempt=1,
            selected_skills=list(selected), skill_index=index,
            is_admin=config.is_admin(user_id), user_resources=[], user_config=None, site_rules=SiteRules(),
            withheld_scopes=withheld,
        )
        argv = executor.build_bwrap_cmd(
            ["true"], config, task, runtime.developer, [], user_temp,
            profile=SandboxProfile.NATIVE, withheld_scopes=withheld,
        )
        _read, write, _denied = executor.native_fs_roots(
            config, task, runtime.developer, [], user_temp, withheld_scopes=withheld,
        )
    binds = [argv[i + 2] for i, word in enumerate(argv) if word == "--bind"]
    return runtime, binds, [str(p) for p in write]


class TestTheSeamsAgree:
    """ISSUE-320: a cache under the tree with no bind over it can be swapped for a link."""

    def test_an_admin_gets_all_of_it(self, config, tmp_path):
        runtime, binds, write = _reach(config, tmp_path, "alice", frozenset())
        tree = Path(config.developer.repos_dir) / "alice"
        cache = tree / ".package-caches"
        assert runtime.developer.root == tree
        assert runtime.env["DEVELOPER_REPOS_DIR"] == str(tree)
        assert runtime.env["XDG_CACHE_HOME"] == str(cache)
        # The token in `[developer]` is nobody's, an admin included.
        assert "fixture-token" not in repr((runtime.env, runtime.proxy_ctx.credential_env))
        assert binds.index(str(tree)) > binds.index(str(cache))
        assert str(tree) in write and str(cache) not in write

    def test_the_skill_is_authorized_by_the_scope_and_not_by_a_token(self, config, tmp_path):
        config.developer.gitlab_token = config.developer.github_token = ""
        _give_develop(config, "bob")
        for n, (user, withheld, selected, authorized) in enumerate((
            ("alice", frozenset(), (), True),
            ("bob", frozenset(), (), True),
            ("bob", frozenset({"developer"}), ("developer",), False),
            ("carla", frozenset(), ("developer",), False),
        )):
            config.temp_dir = tmp_path / f"tmp-{n}"
            (tmp_path / f"run-{n}").mkdir()
            runtime, _, _ = _reach(config, tmp_path / f"run-{n}", user, withheld, selected)
            assert ("developer" in runtime.authorized_skills) is authorized, (user, withheld)

    def test_a_user_with_the_permission_gets_that_and_no_more_of_an_admins_reach(
        self, config, tmp_path,
    ):
        _give_develop(config, "bob")
        repos = Path(config.developer.repos_dir)
        for user in ("alice", "bob"):
            (repos / user).mkdir()
            (tmp_path / "mount" / "Users" / user).mkdir(parents=True)
        runtime, binds, write = _reach(config, tmp_path, "bob", frozenset())
        tree, cache = repos / "bob", repos / "bob" / ".package-caches"
        assert runtime.developer.root == tree
        assert runtime.env["DEVELOPER_REPOS_DIR"] == str(tree)
        assert runtime.env["XDG_CACHE_HOME"] == str(cache)
        assert binds.index(str(tree)) > binds.index(str(cache))
        assert str(tree) in write and str(cache) not in write
        # Nobody else's tree, nobody else's workspace, and not the root of either.
        elsewhere = (repos / "alice", tmp_path / "mount" / "Users" / "alice")
        roots = (repos, tmp_path / "mount", tmp_path / "mount" / "Users")
        for path in (*binds, *write):
            assert Path(path) not in roots
            assert not any(Path(path).is_relative_to(other) for other in elsewhere)
        # The registries come with the skill; the operator's forge token does not.
        assert "developer" in runtime.authorized_skills
        assert "registry.npmjs.org:443" in executor._build_network_allowlist(
            config, sorted(runtime.authorized_skills))
        assert "fixture-token" not in repr((runtime.env, runtime.proxy_ctx.credential_env))
        assert config.is_admin("bob") is False

    @pytest.mark.parametrize("user_id, withheld", [
        ("bob", frozenset()), ("alice", frozenset({"developer"})),
    ])
    def test_without_the_scope_there_is_none_of_it(self, config, tmp_path, user_id, withheld):
        runtime, binds, write = _reach(config, tmp_path, user_id, withheld)
        repos = config.developer.repos_dir
        assert runtime.developer is None
        assert "DEVELOPER_REPOS_DIR" not in runtime.env
        assert "XDG_CACHE_HOME" not in runtime.env
        assert "GITLAB_TOKEN" not in runtime.proxy_ctx.credential_env
        assert not [p for p in (*binds, *write) if p.startswith(repos)]
        assert list(Path(repos).iterdir()) == []


def test_no_bundled_skill_marks_a_variable_admin_only():
    """Development is a permission, and a variable marked so would leave out its other users."""
    index = load_skill_index(Path("config/skills"), SRC / "skills")
    assert not [n for n, meta in index.items() if any(s.admin_only for s in meta.env_specs)]


def _names_development(node: ast.AST) -> bool:
    if not isinstance(node, ast.Attribute):
        return False
    if node.attr == "repos_dir":
        return True
    owner = node.value
    name = owner.attr if isinstance(owner, ast.Attribute) else getattr(owner, "id", "")
    return node.attr == "enabled" and name in {"developer", "dev"}


def _asks_admin(node: ast.AST) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == "is_admin") or (
        isinstance(node, ast.Name) and node.id == "is_admin"
    )


def _admin_beside_developer(source: str) -> set[str]:
    found = set()
    for func in ast.walk(ast.parse(source)):
        if isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
            nodes = list(ast.walk(func))
            if any(map(_names_development, nodes)) and any(map(_asks_admin, nodes)):
                found.add(func.name)
    return found


def test_no_seam_spells_out_the_admin_expression():
    found = {
        f"{path.relative_to(SRC)}:{name}"
        for path in SRC.rglob("*.py")
        for name in _admin_beside_developer(path.read_text(encoding="utf-8"))
    }
    assert found == set()


@pytest.mark.parametrize("body", [
    "return config.is_admin(u) and config.developer.enabled",
    "dev = config.developer\n    return is_admin and dev.repos_dir",
])
def test_the_source_test_sees_a_leftover(body):
    assert _admin_beside_developer(f"def f(config, u, is_admin):\n    {body}\n") == {"f"}
