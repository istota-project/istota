"""What a task may write in the All users group: everything for an admin, nothing else.

The folder's text is read by every other user's tasks, so the bind, the native
file roots, the prompt and the two host-side skill CLIs (`memory --group`,
`kv --group`) follow one rule, `groups.system.task_read_only_groups`. Other
groups stay writable for every member.
"""

from __future__ import annotations

import json

import pytest

from istota import db, storage
from istota.config import UserConfig
from istota.groups.system import reconcile_all_users, task_read_only_groups
from istota.sandbox.plan import user_data_mounts
from tests import test_shared_room_restriction as harness
from tests.test_shared_room_restriction import _room, _run

config = harness.config
_bwrap_flag_cache = harness._bwrap_flag_cache


@pytest.fixture
def groups(config):
    """All users and an ordinary group, alice an ordinary member of both."""
    config.users = {"alice": UserConfig(), "bob": UserConfig()}
    config.admin_users = {"bob"}
    with db.get_db(config.db_path) as conn:
        everyone = reconcile_all_users(conn, config, registry_complete=True)["group_id"]
        db.create_group(conn, "fam", kind="family", display_name="Fam", created_by="operator")
        db.add_group_member(conn, "fam", "alice", added_by="operator")
    storage.ensure_group_directories(config, everyone, display_name="All users")
    storage.ensure_group_directories(config, "fam", display_name="Fam")
    return everyone


def _modes(config, user_id, group_ids):
    mounts = user_data_mounts(config, user_id=user_id, conversation_token=None, user_resources=[],
                              withheld_scopes=frozenset(), group_ids=group_ids)
    return {m.source.name: m.mode for m in mounts if m.reason == "nextcloud_group_dir"}


class TestTheMount:
    def test_read_only_for_a_member_and_writable_for_an_admin(self, config, groups):
        assert _modes(config, "alice", [groups, "fam"]) == {groups: "ro", "fam": "rw"}
        assert _modes(config, "bob", [groups]) == {groups: "rw"}

    def test_an_unreadable_database_leaves_nothing_writable(self, config, groups, tmp_path):
        config.db_path = tmp_path / "absent" / "istota.db"
        assert _modes(config, "alice", [groups, "fam"]) == {groups: "ro", "fam": "ro"}
        assert _modes(config, "bob", [groups, "fam"]) == {groups: "rw", "fam": "rw"}

    def test_the_only_user_of_an_install_is_its_admin(self, config, groups):
        config.users, config.admin_users = {"alice": UserConfig()}, set()
        assert task_read_only_groups(config, "alice", [groups]) == frozenset()


def _linked_room(config, group_id):
    token = _room(config, shared=False)
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE rooms SET group_id = ? WHERE token = ?",
                     (group_id, db._canonical_room_token(conn, token, cross_surface=False)))
    return token


@pytest.mark.parametrize("admin", [False, True])
def test_a_task_in_a_linked_room(config, groups, admin):
    """The whole task: the bwrap argv, the prompt's folder line and the proxy env."""
    config.admin_users = {"alice"} if admin else {"bob"}
    seen = _run(config, _linked_room(config, groups))
    folder = str((config.workspace_path / "Groups" / groups).resolve())
    flag = seen["argv"][seen["argv"].index(folder) - 1]
    assert flag == ("--bind" if admin else "--ro-bind")
    assert seen["proxy_base_env"]["ISTOTA_TASK_GROUPS"] == groups
    assert seen["proxy_base_env"].get("ISTOTA_READ_ONLY_GROUPS", "") == ("" if admin else groups)
    assert "ISTOTA_READ_ONLY_GROUPS" not in seen["model_env"]


@pytest.fixture
def skill_env(config, groups, monkeypatch):
    monkeypatch.setenv("NEXTCLOUD_MOUNT_PATH", str(config.workspace_path))
    monkeypatch.setenv("ISTOTA_USER_ID", "alice")
    monkeypatch.setenv("ISTOTA_BOT_DIR_NAME", "istota")
    monkeypatch.setenv("ISTOTA_DB_PATH", str(config.db_path))
    monkeypatch.setenv("ISTOTA_TASK_GROUPS", f"{groups},fam")
    monkeypatch.setenv("ISTOTA_READ_ONLY_GROUPS", groups)
    for name in ("ISTOTA_CONVERSATION_TOKEN", "ISTOTA_DEFERRED_DIR", "ISTOTA_TASK_ID"):
        monkeypatch.delenv(name, raising=False)
    return groups


def _call(main, argv, capsys):
    code = 0
    try:
        code = main(argv) or 0
    except SystemExit as exc:
        code = exc.code or 0
    return code, json.loads(capsys.readouterr().out)


class TestTheMemorySkill:
    def test_a_write_is_refused_and_a_read_is_not(self, config, skill_env, capsys):
        from istota.skills.memory import main

        path = config.workspace_path / "Groups" / skill_env / "GROUP.md"
        before = path.read_bytes()
        for argv in (
            ["append", "--group", skill_env, "--heading", "Reference", "--line", "x"],
            ["add-heading", "--group", skill_env, "--heading", "New", "--line", "x"],
        ):
            code, out = _call(main, argv, capsys)
            assert code == 1
            assert "admin" in out["error"]
        assert path.read_bytes() == before
        code, out = _call(main, ["headings", "--group", skill_env], capsys)
        assert code == 0, out

    def test_another_group_takes_the_write(self, config, skill_env, capsys):
        from istota.skills.memory import main

        code, out = _call(main, ["append", "--group", "fam", "--heading", "Reference", "--line", "x"], capsys)
        assert code == 0, out


KV_WRITES = [
    ["set", "ns", "k", '"v"'], ["delete", "ns", "k"], ["set-add", "ns", "k", "a"],
    ["set-remove", "ns", "k", "a"], ["set-trim", "ns", "k", "--keep-newest", "1"],
]


class TestTheKvSkill:
    @pytest.mark.parametrize("argv", KV_WRITES, ids=lambda argv: argv[0])
    def test_a_write_is_refused_and_a_read_is_not(self, config, skill_env, capsys, argv):
        from istota.skills.kv import main

        with db.get_db(config.db_path) as conn:
            db.group_kv_set(conn, skill_env, "ns", "k", '["a", "b"]', "bob")
        code, out = _call(main, [*argv, "--group", skill_env], capsys)
        assert code == 1
        assert "admin" in out["error"]
        with db.get_db(config.db_path) as conn:
            assert db.group_kv_get(conn, skill_env, "ns", "k")["value"] == '["a", "b"]'
        code, out = _call(main, ["get", "ns", "k", "--group", skill_env], capsys)
        assert code == 0, out

    @pytest.mark.parametrize("admin", [False, True])
    def test_a_deferred_write_is_decided_again(self, config, groups, tmp_path, admin):
        from istota.scheduler import _process_deferred_kv_ops

        config.admin_users = {"alice"} if admin else {"bob"}
        token = _linked_room(config, groups)
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, db.create_task(
                conn, prompt="t", user_id="alice", source_type="talk", conversation_token=token))
        (tmp_path / f"task_{task.id}_kv_ops.json").write_text(json.dumps(
            [{"op": "set", "namespace": "ns", "key": "k", "value": '"v"', "scope": f"group:{groups}"}]))
        assert _process_deferred_kv_ops(config, task, tmp_path) == int(admin)
