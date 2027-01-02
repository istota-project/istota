"""An account nobody reads, and who it answers to: `notifications.keepers`.

The two profile columns, the one module that reads them, and the refusals every
writer shares. The writers themselves are driven in `test_cli_user_ensure.py`,
`test_settings_plan_profiles.py` and `test_admin_user_api.py`.
"""

from __future__ import annotations

import logging
import sqlite3

import pytest

from istota import db, user_profiles
from istota.config import Config, UserConfig, load_config
from istota.groups import service
from istota.groups.rooms import create_group_room
from istota.groups.system import reconcile_all_users
from istota.notifications import keepers, store
from istota.scheduler import run_cleanup_checks
from istota.webui import auth

USERS = ("alice", "bob", "carol", "dana", "frontdesk", "bookings")


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    config = Config(
        db_path=path, workspace_path=tmp_path / "workspace", admin_users={"dana"},
        users={name: UserConfig(display_name=name.title()) for name in USERS},
    )
    for name in USERS:
        user_profiles.ensure_profile(path, name)
    return config


@pytest.fixture
def conn(config):
    with db.get_db(config.db_path) as opened:
        yield opened


def _group(conn, config, group_id="support", members=("alice", "bob")):
    conn.commit()
    service.create_group(conn, config, group_id, actor_id="dana", is_admin=True, expected_revision=0,
                         owners=[members[0]], display_name=group_id.title())
    for member in members[1:]:
        db.add_group_member(conn, group_id, member, added_by="dana")


def _room(conn, group_id="support", owner="alice", name="Intake"):
    conn.commit()
    return create_group_room(conn, owner, group_id, name, f"request-{group_id}-{name}")["room"].token


def _write(conn, config, account, answers_to, room=""):
    """Past every check, as a hand-edited row or an older release would be."""
    user_profiles.update_profile(config.db_path, account, conn=conn,
                                 answers_to=answers_to, answers_to_room=room)


def _disable(conn, user_id):
    conn.execute("INSERT INTO web_auth_identities (user_id, email, disabled) VALUES (?, ?, 1)",
                 (user_id, f"{user_id}@example.com"))


def _all_users(conn, config):
    conn.commit()
    return reconcile_all_users(conn, config)["group_id"]


def _archive(conn, group_id="support"):
    conn.commit()
    service.archive_group(conn, group_id, actor_id="dana", is_admin=True, confirm=True,
                          expected_revision=db.get_group(conn, group_id)["revision"])


class TestTheColumns:
    def test_an_account_is_monitored_unless_told_otherwise(self, config):
        profile = user_profiles.get_profile(config.db_path, "frontdesk")
        assert (profile.answers_to, profile.answers_to_room) == ("", "")

    def test_only_an_admin_may_write_them(self):
        for field in (*keepers.FIELDS, "send_from_own_address"):
            assert field in user_profiles.ADMIN_EDITABLE_FIELDS
            assert field not in user_profiles.SELF_EDITABLE_FIELDS

    def test_an_existing_database_gets_them_as_a_new_one_does(self, config, tmp_path):
        fresh = tmp_path / "fresh.db"
        db.init_db(fresh)
        with sqlite3.connect(config.db_path) as conn:
            for field in (*keepers.FIELDS, "send_from_own_address"):
                conn.execute(f"ALTER TABLE user_profiles DROP COLUMN {field}")
        db.init_db(config.db_path)

        def columns(path):
            with sqlite3.connect(path) as conn:
                return {tuple(row[1:]) for row in conn.execute("PRAGMA table_info(user_profiles)")}

        assert columns(config.db_path) == columns(fresh)
        profile = user_profiles.get_profile(config.db_path, "frontdesk")
        assert (profile.answers_to, profile.send_from_own_address) == ("", False)


class TestTheTomlSeed:
    def _load(self, tmp_path, lines):
        path = tmp_path / "config.toml"
        path.write_text(f'db_path = "{tmp_path / "seed.db"}"\n[users.frontdesk]\n{lines}\n')
        return load_config(path)

    def test_it_reaches_a_new_row_through_both_seeds(self, tmp_path):
        config = self._load(tmp_path, 'answers_to = "group:support"\nanswers_to_room = " tok "\n'
                            "send_from_own_address = true")
        user = config.users["frontdesk"]
        assert (user.answers_to, user.answers_to_room) == ("group:support", "tok")
        assert user.send_from_own_address
        db.init_db(config.db_path)
        user_profiles.import_from_user_configs(config.db_path, config.users)
        profile = user_profiles.get_profile(config.db_path, "frontdesk")
        assert (profile.answers_to, profile.answers_to_room) == ("group:support", "tok")
        assert profile.send_from_own_address
        seeded = user_profiles.ensure_profile(config.db_path, "bookings", seed_from=user)
        assert (seeded.answers_to, seeded.answers_to_room) == ("group:support", "tok")
        assert seeded.send_from_own_address

    @pytest.mark.parametrize("line", ['answers_to = "support"', "answers_to = 3", 'answers_to = "role:x"'])
    def test_a_value_that_names_nobody_is_dropped_with_a_warning(self, tmp_path, caplog, line):
        with caplog.at_level(logging.WARNING):
            config = self._load(tmp_path, line)
        assert config.users["frontdesk"].answers_to == ""
        assert [r for r in caplog.records if "answers_to" in r.getMessage()]

    def test_the_row_wins_over_the_file(self, config):
        user_profiles.update_profile(config.db_path, "frontdesk", answers_to="user:alice")
        user = UserConfig(answers_to="user:bob", send_from_own_address=True)
        user_profiles.merge_into_user_config(
            user_profiles.get_profile(config.db_path, "frontdesk"), user)
        assert (user.answers_to, user.send_from_own_address) == ("user:alice", False)


class TestKeepingFor:
    def test_a_normal_account_has_none(self, conn, config):
        assert keepers.keeping_for(conn, config, "frontdesk") is None
        assert keepers.keeping_for(conn, config, "nobody") is None

    def test_a_user(self, conn, config):
        _write(conn, config, "frontdesk", "user:alice")
        assert keepers.keeping_for(conn, config, "frontdesk") == keepers.Keeping(
            account_id="frontdesk", holder_kind="user", holder_id="alice", members=("alice",), room_token=None)

    def test_a_group_without_the_account_itself(self, conn, config):
        _group(conn, config, members=("alice", "bob", "frontdesk"))
        _write(conn, config, "frontdesk", "group:support")
        keeping = keepers.keeping_for(conn, config, "frontdesk")
        assert (keeping.holder_kind, keeping.holder_id, keeping.members) == ("group", "support", ("alice", "bob"))

    def test_an_admin_account_is_a_normal_one(self, conn, config):
        _write(conn, config, "dana", "user:alice")
        assert keepers.keeping_for(conn, config, "dana") is None

    def test_it_reads_the_row_and_not_the_loaded_config(self, conn, config):
        config.users["frontdesk"].answers_to = "user:bob"
        assert keepers.keeping_for(conn, config, "frontdesk") is None
        _write(conn, config, "frontdesk", "user:alice")
        assert keepers.keeping_for(conn, config, "frontdesk").members == ("alice",)

    def test_a_disabled_keeper_leaves_nobody(self, conn, config):
        _write(conn, config, "frontdesk", "user:alice")
        _disable(conn, "alice")
        assert keepers.keeping_for(conn, config, "frontdesk").members == ()

    def test_a_removed_keeper_leaves_nobody(self, conn, config):
        _write(conn, config, "frontdesk", "user:alice")
        del config.users["alice"]
        assert keepers.keeping_for(conn, config, "frontdesk").members == ()

    def test_a_disabled_member_is_left_out(self, conn, config):
        _group(conn, config)
        _write(conn, config, "frontdesk", "group:support")
        _disable(conn, "bob")
        assert keepers.keeping_for(conn, config, "frontdesk").members == ("alice",)

    def test_an_archived_group_leaves_nobody(self, conn, config):
        _group(conn, config)
        _write(conn, config, "frontdesk", "group:support")
        _archive(conn)
        assert keepers.keeping_for(conn, config, "frontdesk").members == ()

    def test_a_system_group_leaves_nobody(self, conn, config):
        group_id = _all_users(conn, config)
        _write(conn, config, "frontdesk", f"group:{group_id}")
        assert db.is_group_member(conn, group_id, "alice")
        assert keepers.keeping_for(conn, config, "frontdesk").members == ()

    def test_an_unmonitored_member_is_left_out(self, conn, config):
        _group(conn, config, members=("alice", "bookings"))
        _write(conn, config, "bookings", "user:bob")
        _write(conn, config, "frontdesk", "group:support")
        assert keepers.keeping_for(conn, config, "frontdesk").members == ("alice",)
        _write(conn, config, "frontdesk", "user:bookings")
        assert keepers.keeping_for(conn, config, "frontdesk").members == ()

    def test_a_value_that_names_nobody_reads_as_normal(self, conn, config, caplog):
        _write(conn, config, "frontdesk", "support")
        with caplog.at_level(logging.WARNING):
            assert keepers.keeping_for(conn, config, "frontdesk") is None
        assert "frontdesk" in caplog.text


class TestTheRoom:
    def _token(self, conn, config, room):
        _write(conn, config, "frontdesk", "group:support", room)
        return keepers.keeping_for(conn, config, "frontdesk").room_token

    def test_the_groups_own_room(self, conn, config):
        _group(conn, config)
        token = _room(conn)
        assert self._token(conn, config, token) == token

    def test_a_room_that_stopped_being_usable(self, conn, config):
        _group(conn, config)
        archived, off = _room(conn, name="Old"), _room(conn, name="Quiet")
        db.set_room_archived(conn, archived, True)
        conn.execute("INSERT INTO room_policy (room_token, vetoed_at) VALUES (?, datetime('now')) "
                     "ON CONFLICT (room_token) DO UPDATE SET vetoed_at = excluded.vetoed_at", (off,))
        for token in (archived, off, "gone"):
            assert self._token(conn, config, token) is None

    def test_a_room_of_another_group_or_only_linked_to_this_one(self, conn, config):
        _group(conn, config)
        _group(conn, config, "press", members=("carol",))
        elsewhere = _room(conn, "press", "carol")
        linked = db.create_web_chat_room(conn, "alice", "Linked").token
        db.set_room_group(conn, linked, "support")
        for token in (elsewhere, linked):
            assert self._token(conn, config, token) is None


class TestWhoMayAnswer:
    def test_the_account_and_its_current_keepers(self, conn, config):
        _group(conn, config)
        _write(conn, config, "frontdesk", "group:support")

        def may(actor):
            return keepers.may_answer_for(conn, config, actor, "frontdesk")

        assert may("frontdesk") and may("alice") and may("bob")
        assert not may("carol") and not may("dana") and not may("")
        db.end_group_membership(conn, "support", "bob", ended_by="alice")
        assert not may("bob")

    def test_nobody_answers_for_a_normal_account(self, conn, config):
        assert not keepers.may_answer_for(conn, config, "alice", "frontdesk")
        assert keepers.may_answer_for(conn, config, "frontdesk", "frontdesk")

    def test_a_database_error_raises(self, conn, config):
        conn.execute("ALTER TABLE user_profiles RENAME TO elsewhere")
        with pytest.raises(sqlite3.Error):
            keepers.may_answer_for(conn, config, "alice", "frontdesk")

    def test_accounts_kept_by_is_the_inverse(self, conn, config):
        _group(conn, config)
        _group(conn, config, "press", members=("carol",))
        _write(conn, config, "frontdesk", "group:support")
        _write(conn, config, "bookings", "user:alice")
        _write(conn, config, "dana", "user:alice")
        _write(conn, config, "carol", "user:carol")
        for user in USERS:
            kept = keepers.accounts_kept_by(conn, config, user)
            assert kept == [a for a in sorted(USERS) if a != user
                            and keepers.may_answer_for(conn, config, user, a)], user
        assert keepers.accounts_kept_by(conn, config, "alice") == ["bookings", "frontdesk"]
        assert keepers.accounts_kept_by(conn, config, "bob") == ["frontdesk"]
        _archive(conn)
        assert keepers.accounts_kept_by(conn, config, "bob") == []


class TestValidate:
    def _refused(self, conn, config, answers_to, room="", account="frontdesk"):
        with pytest.raises(keepers.KeeperRefused) as raised:
            keepers.validate(conn, config, account, answers_to, room)
        assert raised.value.field in str(raised.value)
        return raised.value

    def test_what_it_accepts(self, conn, config):
        _group(conn, config)
        token = _room(conn)
        for given, stored in (
            (("", ""), ("", "")),
            ((" user:alice ", ""), ("user:alice", "")),
            (("group:support", ""), ("group:support", "")),
            (("group:support", f" {token} "), ("group:support", token)),
        ):
            assert keepers.validate(conn, config, "frontdesk", *given) == stored

    @pytest.mark.parametrize("value", ["alice", "user:", "group:", "role:alice", "user: alice", ":alice"])
    def test_a_malformed_value(self, conn, config, value):
        assert self._refused(conn, config, value).field == "answers_to"

    def test_an_admin_account_may_only_be_cleared(self, conn, config):
        assert "admin" in str(self._refused(conn, config, "user:alice", account="dana"))
        assert keepers.validate(conn, config, "dana", "", "") == ("", "")

    def test_the_account_itself(self, conn, config):
        self._refused(conn, config, "user:frontdesk")

    def test_a_keeper_who_could_receive_nothing(self, conn, config):
        self._refused(conn, config, "user:nobody")
        _disable(conn, "alice")
        self._refused(conn, config, "user:alice")
        _write(conn, config, "bookings", "user:bob")
        assert "bookings" in str(self._refused(conn, config, "user:bookings"))

    def test_an_account_that_others_answer_to(self, conn, config):
        _write(conn, config, "bookings", "user:frontdesk")
        assert "bookings" in str(self._refused(conn, config, "user:alice"))
        assert keepers.validate(conn, config, "frontdesk", "", "") == ("", "")

    def test_a_group_that_cannot_keep(self, conn, config):
        self._refused(conn, config, "group:nowhere")
        self._refused(conn, config, f"group:{_all_users(conn, config)}")
        _group(conn, config)
        _archive(conn)
        self._refused(conn, config, "group:support")

    def test_a_room_that_is_not_the_groups(self, conn, config):
        _group(conn, config)
        _group(conn, config, "press", members=("carol",))
        elsewhere, archived = _room(conn, "press", "carol"), _room(conn)
        db.set_room_archived(conn, archived, True)
        for answers_to, room in (("", archived), ("user:alice", archived), ("group:support", elsewhere),
                                 ("group:support", archived), ("group:support", "gone")):
            assert self._refused(conn, config, answers_to, room).field == "answers_to_room"


class TestValidateUpdate:
    """What a writer asks: only a change is judged, on what would be stored."""

    def _update(self, conn, config, updates, account="frontdesk"):
        stored = user_profiles.get_profile(config.db_path, account, conn=conn)
        keepers.validate_update(conn, config, account, updates, stored)

    def test_a_stored_value_that_went_stale_does_not_refuse_a_save(self, conn, config):
        _group(conn, config)
        token = _room(conn)
        _write(conn, config, "frontdesk", "group:support", token)
        _archive(conn)
        self._update(conn, config, {"display_name": "Front desk"})
        self._update(conn, config, {"answers_to": "group:support", "answers_to_room": token})
        self._update(conn, config, {"answers_to_room": ""})
        self._update(conn, config, {"answers_to": "", "answers_to_room": ""})
        with pytest.raises(keepers.KeeperRefused):
            self._update(conn, config, {"answers_to_room": "other"})

    def test_a_field_left_out_counts_as_stored(self, conn, config):
        _group(conn, config)
        _group(conn, config, "press", members=("carol",))
        _write(conn, config, "frontdesk", "group:support", _room(conn))
        for answers_to in ("group:press", ""):
            with pytest.raises(keepers.KeeperRefused) as raised:
                self._update(conn, config, {"answers_to": answers_to})
            assert raised.value.field == "answers_to_room"

    def test_a_new_account_is_judged_whole(self, conn, config):
        keepers.validate_update(conn, config, "reception", {"answers_to": "user:alice"}, None)
        with pytest.raises(keepers.KeeperRefused):
            keepers.validate_update(conn, config, "reception", {"answers_to": "user:nobody"}, None)

    def test_provisioning_without_a_config_refuses_rather_than_guesses(self, config):
        with pytest.raises(user_profiles.ProvisioningRefused) as raised:
            user_profiles.provision_user(config.db_path, "frontdesk", {"answers_to": "user:alice"})
        assert raised.value.field == "answers_to"
        assert user_profiles.get_profile(config.db_path, "frontdesk").answers_to == ""


@pytest.fixture
def admins(tmp_path, monkeypatch):
    path = tmp_path / "admins"
    path.write_text("dana\n")
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(path))
    return path


def _rows(config):
    with db.get_db(config.db_path) as conn:
        return [dict(row) for row in conn.execute(
            "SELECT * FROM notifications WHERE dedup_key LIKE 'account-needs-keeper:%' ORDER BY user_id, dedup_key"
        )]


def _keep(config, answers_to, members=(), account="frontdesk"):
    with db.get_db(config.db_path) as conn:
        if members:
            _group(conn, config, members=members)
        _write(conn, config, account, answers_to)


def _leave(config, user_id, actor=None):
    actor = actor or user_id
    with db.get_db(config.db_path) as conn:
        service.change_membership(conn, config, "support", user_id, actor_id=actor, is_admin=actor == "dana",
                                  expected_revision=db.get_group(conn, "support")["revision"], role=None)


def _disable_login(config, user_id):
    auth.upsert_identity(config.db_path, user_id, f"{user_id}@example.com")
    auth.set_disabled(config.db_path, user_id, True)


def _archive_support(config):
    with db.get_db(config.db_path) as conn:
        _archive(conn)


def _becomes_unmonitored(config, user_id):
    user_profiles.provision_user(config.db_path, user_id, {"answers_to": "user:carol"}, config=config)


WAYS_TO_LOSE_THE_LAST_KEEPER = [
    pytest.param("user:alice", (), lambda c: _disable_login(c, "alice"), "disabled", id="user-disabled"),
    pytest.param("user:alice", (), lambda c: user_profiles.delete_profile(c.db_path, "alice"),
                 "does not exist", id="user-removed"),
    pytest.param("user:alice", (), lambda c: _write_row(c, "alice", "user:carol"),
                 "answers to somebody else", id="user-made-unmonitored-past-the-checks"),
    pytest.param("group:support", ("alice",), lambda c: _leave(c, "alice"), "no member", id="last-member-leaves"),
    pytest.param("group:support", ("alice",), lambda c: _leave(c, "alice", "dana"), "no member",
                 id="last-member-taken-out"),
    pytest.param("group:support", ("alice", "bob"), _archive_support, "archived", id="group-archived"),
    pytest.param("group:support", ("alice",), lambda c: _disable_login(c, "alice"), "no member",
                 id="last-member-disabled"),
    pytest.param("group:support", ("alice",), lambda c: user_profiles.delete_profile(c.db_path, "alice"),
                 "no member", id="last-member-removed"),
    pytest.param("group:support", ("alice",), lambda c: _becomes_unmonitored(c, "alice"), "no member",
                 id="last-member-made-unmonitored"),
]


def _write_row(config, account, answers_to):
    with db.get_db(config.db_path) as conn:
        _write(conn, config, account, answers_to)


class TestNobodyIsLeft:
    @pytest.mark.parametrize("answers_to, members, lose, reason", WAYS_TO_LOSE_THE_LAST_KEEPER)
    def test_the_admins_are_told_at_once(self, config, admins, answers_to, members, lose, reason):
        user_profiles.update_profile(config.db_path, "frontdesk", display_name="Front desk")
        _keep(config, answers_to, members)
        assert _rows(config) == []
        lose(config)
        (row,) = _rows(config)
        assert (row["user_id"], row["source"], row["dedup_key"], row["state"]) == (
            "dana", "task_alert", "account-needs-keeper:frontdesk", "open")
        assert row["title"] == "Nobody receives what Front desk reports"
        assert reason in row["body"] and answers_to.partition(":")[2] in row["body"]
        assert row["push_pending"] == 1

    @pytest.mark.parametrize("lose", [
        lambda c: _leave(c, "bob"), lambda c: _disable_login(c, "bob"),
        lambda c: user_profiles.delete_profile(c.db_path, "bob"), lambda c: _becomes_unmonitored(c, "bob"),
    ])
    def test_a_keeper_less_with_one_left_tells_nobody(self, config, admins, lose):
        _keep(config, "group:support", ("alice", "bob"))
        lose(config)
        run_cleanup_checks(config)
        assert _rows(config) == []

    def test_a_later_user_with_a_removed_ones_id_is_not_appointed(self, config, admins):
        _keep(config, "user:alice")
        user_profiles.delete_profile(config.db_path, "alice")
        user_profiles.provision_user(config.db_path, "alice", {"display_name": "Somebody new"}, config=config)
        with db.get_db(config.db_path) as conn:
            assert keepers.is_kept(conn, config, "frontdesk")
            assert not keepers.may_answer_for(conn, config, "alice", "frontdesk")
            assert keepers.accounts_kept_by(conn, config, "alice") == []

    def test_the_setting_itself_can_name_nobody(self, config, admins):
        _keep(config, "group:support", ("bookings",), account="bookings")
        assert [row["dedup_key"] for row in _rows(config)] == ["account-needs-keeper:bookings"]

    def test_an_account_that_answers_to_somebody_else_is_left_alone(self, config, admins):
        _keep(config, "user:alice")
        _keep(config, "user:bob", account="bookings")
        _disable_login(config, "alice")
        assert [row["dedup_key"] for row in _rows(config)] == ["account-needs-keeper:frontdesk"]

    def test_two_ids_that_differ_in_punctuation_have_a_row_each(self, config, admins):
        for account in ("front.desk", "front-desk"):
            config.users[account] = UserConfig(display_name=account)
            user_profiles.ensure_profile(config.db_path, account)
            _keep(config, "user:alice", account=account)
        _disable_login(config, "alice")
        assert len(_rows(config)) == 2

    def test_with_no_named_admin_nobody_is_told(self, config, admins):
        admins.write_text("someone-without-a-profile\n")
        _keep(config, "user:alice")
        _disable_login(config, "alice")
        assert _rows(config) == []

    def test_an_alert_that_fails_does_not_refuse_the_change(self, config, admins, monkeypatch, caplog):
        _keep(config, "user:alice")

        def broken(*args):
            raise sqlite3.OperationalError("no such table")

        monkeypatch.setattr(keepers, "keeping_for", broken)
        _disable_login(config, "alice")
        assert auth.get_identity(config.db_path, "alice").disabled
        assert "OperationalError" in caplog.text


class TestTheDailyCheck:
    def _lost(self, config):
        """The keeper disabled by hand, which no path sees."""
        _keep(config, "user:alice")
        with db.get_db(config.db_path) as conn:
            _disable(conn, "alice")

    def _age(self, config, hours):
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "UPDATE notifications SET updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', updated_at, ?), push_pending = 0",
                (f"-{hours} hours",))

    def test_it_tells_the_admins_once_and_not_on_every_pass(self, config, admins):
        self._lost(config)
        for _ in range(3):
            run_cleanup_checks(config)
        (row,) = _rows(config)
        assert (row["user_id"], row["occurrences"], row["push_pending"]) == ("dana", 1, 1)

    def test_a_row_somebody_closed_comes_back_the_next_day_without_a_push(self, config, admins):
        self._lost(config)
        run_cleanup_checks(config)
        with db.get_db(config.db_path) as conn:
            assert store.dismiss(conn, _rows(config)[0]["id"], "dana")
        self._age(config, 23)
        run_cleanup_checks(config)
        assert _rows(config)[0]["state"] == "dismissed"
        self._age(config, 2)
        run_cleanup_checks(config)
        (row,) = _rows(config)
        assert (row["state"], row["push_pending"]) == ("open", 0)

    def test_it_stops_once_somebody_is_appointed(self, config, admins):
        self._lost(config)
        run_cleanup_checks(config)
        _write_row(config, "frontdesk", "user:bob")
        self._age(config, 25)
        run_cleanup_checks(config)
        assert _rows(config)[0]["occurrences"] == 1

    def test_it_follows_a_config_that_makes_the_account_an_admin(self, config, admins):
        self._lost(config)
        config.admin_users = {"dana", "frontdesk"}
        run_cleanup_checks(config)
        assert _rows(config) == []


def test_the_choices_are_what_the_writers_take(conn, config):
    """The picker offers an admin nothing that saving would refuse."""
    _group(conn, config)
    _group(conn, config, "closed")
    room, old = _room(conn), _room(conn, name="Old")
    db.set_room_archived(conn, old, True)
    linked = db.create_web_chat_room(conn, "alice", "Linked").token
    db.set_room_group(conn, linked, "support")
    db.archive_group(conn, "closed")
    _all_users(conn, config)
    _write(conn, config, "bookings", "group:support")
    _disable(conn, "bob")

    offered = keepers.choices(conn, config, "frontdesk")

    assert offered == {
        "users": [{"user_id": u, "display_name": u.title()} for u in ("alice", "carol", "dana")],
        "groups": [{"group_id": "support", "display_name": "Support",
                    "rooms": [{"token": room, "name": "Intake"}]}],
    }
    for user in offered["users"]:
        keepers.validate(conn, config, "frontdesk", f"user:{user['user_id']}", "")
    keepers.validate(conn, config, "frontdesk", "group:support", room)


def test_the_accounts_a_group_receives_for(conn, config):
    _group(conn, config)
    _write(conn, config, "bookings", "group:support")
    _write(conn, config, "frontdesk", "user:alice")
    _write(conn, config, "dana", "group:support")  # an admin account is a normal one
    assert keepers.accounts_of_group(conn, config, "support") == [
        {"account_id": "bookings", "label": "Bookings"}]
    assert keepers.accounts_of_group(conn, config, "closed") == []
