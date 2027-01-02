"""The alias store (`mail/aliases.py`): minting, filing, the limits and retention.

Every case drives the store on a real database; what the poll does with it is in
`test_email_alias_routing.py`. What the tables look like is compared between the migration and
`schema.sql`, which an upgraded and a fresh install get respectively.
"""

import logging
import sqlite3
import threading
import time

import pytest

from istota import db
from istota.config import EmailAliasConfig, EmailConfig, UserConfig
from istota.mail import aliases
from istota.notifications import store
from istota.notifications.resolvers import task_alert
from istota.scheduler import run_cleanup_checks

DOMAIN = "bot.example.com"


@pytest.fixture
def config(make_config):
    cfg = make_config(
        users={"alice": UserConfig(), "bob": UserConfig()},
        email=EmailConfig(enabled=True, bot_email=f"Istota@{DOMAIN}", catchall_domain=True),
    )
    db.init_db(cfg.db_path)
    return cfg


@pytest.fixture
def conn(config):
    with db.get_db(config.db_path) as connection:
        yield connection


def _file(conn, config, alias, **kw):
    kw.setdefault("sender", "Acme <no-reply@Mail.Acme.example>")
    kw.setdefault("subject", "Your receipt")
    kw.setdefault("body", "Thanks for the order.")
    return aliases.file_message(conn, config, alias, **kw)


def _age(conn, message_id, modifier):
    conn.execute(
        "UPDATE alias_messages SET received_at = datetime('now', ?) WHERE id = ?",
        (modifier, message_id),
    )


class TestTheAddress:
    def test_a_local_part_is_drawn_from_the_alphabet_at_the_configured_length(self, conn, config):
        assert len(aliases.ALIAS_ALPHABET) == len(set(aliases.ALIAS_ALPHABET)) == 31
        assert not set("ilo01") & set(aliases.ALIAS_ALPHABET)
        config.email.alias.local_part_length = 20
        seen = {aliases.mint_alias(conn, config, "alice", "acme").alias for _ in range(20)}
        assert len(seen) == 20
        for address in seen:
            local, domain = address.split("@")
            assert domain == DOMAIN
            assert len(local) == 20 and set(local) <= set(aliases.ALIAS_ALPHABET)

    def test_it_names_neither_the_user_nor_the_service(self, conn, config):
        alias = aliases.mint_alias(conn, config, "alice", "acme", label="  Acme \n shop ")
        assert "alice" not in alias.alias and "acme" not in alias.alias
        assert (alias.user_id, alias.service, alias.purpose, alias.status, alias.label) == (
            "alice", "acme", "notify", "live", "Acme shop")
        assert aliases.get_alias_by_address(conn, alias.alias.upper()) == alias


class TestMinting:
    def _draws(self, monkeypatch, *parts):
        queue = list(parts)
        monkeypatch.setattr(aliases, "generate_local_part", lambda length: queue.pop(0))
        return queue

    def test_a_taken_address_is_drawn_again(self, conn, config, monkeypatch):
        self._draws(monkeypatch, "aaaaaaaaaaaa", "aaaaaaaaaaaa", "bbbbbbbbbbbb")
        aliases.mint_alias(conn, config, "alice", "acme")
        assert aliases.mint_alias(conn, config, "bob", "acme").alias == f"bbbbbbbbbbbb@{DOMAIN}"

    @pytest.mark.parametrize("taken", ["istota", "ab2cd3ef4gh5", "abuse"])
    def test_the_bots_a_users_and_a_reserved_local_part_are_drawn_again(
        self, conn, config, monkeypatch, taken,
    ):
        config.users["AB2cd3ef4gh5"] = UserConfig()
        self._draws(monkeypatch, taken, "bbbbbbbbbbbb")
        assert aliases.mint_alias(conn, config, "alice", "acme").alias == f"bbbbbbbbbbbb@{DOMAIN}"

    def test_a_saturated_generator_fails_rather_than_looping(self, conn, config, monkeypatch):
        drawn = []
        monkeypatch.setattr(
            aliases, "generate_local_part", lambda length: drawn.append(length) or "aaaaaaaaaaaa")
        aliases.mint_alias(conn, config, "alice", "acme")
        drawn.clear()
        with pytest.raises(aliases.AliasRefused) as refused:
            aliases.mint_alias(conn, config, "alice", "acme")
        assert refused.value.reason == "no_free_address"
        assert len(drawn) == 8

    @pytest.mark.parametrize("change, reason", [
        ({"user_id": ""}, "bad_user"),
        ({"user_id": " alice"}, "bad_user"),
        ({"user_id": "../bob"}, "bad_user"),
        ({"service": "Acme Shop"}, "bad_service"),
        ({"service": ""}, "bad_service"),
        ({"purpose": "feed"}, "bad_purpose"),
        ({"feed_ref": "0123456789abcdef"}, "bad_purpose"),
        # Mail to a signup alias can start a task, so no ordinary mint makes one.
        ({"purpose": "signup"}, "bad_purpose"),
    ])
    def test_a_refused_mint_writes_nothing(self, conn, config, change, reason):
        wanted = {"user_id": "alice", "service": "acme", "purpose": "notify", **change}
        with pytest.raises(aliases.AliasRefused) as refused:
            aliases.mint_alias(conn, config, **wanted)
        assert refused.value.reason == reason
        assert conn.execute("SELECT COUNT(*) FROM email_aliases").fetchone()[0] == 0

    def test_the_mode_being_off_is_a_named_refusal(self, conn, config):
        config.email.catchall_domain = False
        with pytest.raises(aliases.AliasRefused, match="catch-all mode is off") as refused:
            aliases.mint_alias(conn, config, "alice", "acme")
        assert refused.value.reason == "catchall_off"

    def test_the_limit_counts_a_users_aliases_that_are_not_revoked(self, conn, config):
        config.email.alias.max_aliases_per_user = 2
        first = aliases.mint_alias(conn, config, "alice", "acme")
        aliases.mint_alias(conn, config, "alice", "acme")
        with pytest.raises(aliases.AliasRefused) as refused:
            aliases.mint_alias(conn, config, "alice", "other")
        assert refused.value.reason == "limit"
        aliases.mint_alias(conn, config, "bob", "acme")
        assert aliases.revoke_alias(conn, "alice", first.id)
        aliases.mint_alias(conn, config, "alice", "other")

    def test_two_connections_cannot_pass_the_limit_together(self, config):
        config.email.alias.max_aliases_per_user = 1
        outcomes, gate = [], threading.Barrier(2)

        def mint():
            with db.get_db(config.db_path) as own:
                gate.wait()
                try:
                    aliases.mint_alias(own, config, "alice", "acme")
                    outcomes.append("minted")
                except aliases.AliasRefused as refused:
                    outcomes.append(refused.reason)

        threads = [threading.Thread(target=mint) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert sorted(outcomes) == ["limit", "minted"]


class TestReadingAndRevoking:
    def test_every_read_and_the_revoke_are_the_owners(self, conn, config):
        alias = aliases.mint_alias(conn, config, "alice", "acme")
        _file(conn, config, alias)
        assert aliases.list_aliases(conn, "bob") == []
        assert aliases.list_messages(conn, "bob", alias.id) == []
        assert aliases.revoke_alias(conn, "bob", alias.id) is False
        assert [a.id for a in aliases.list_aliases(conn, "alice")] == [alias.id]
        assert len(aliases.list_messages(conn, "alice", alias.id)) == 1

    def test_a_revoked_alias_keeps_its_row_and_its_address(self, conn, config):
        alias = aliases.mint_alias(conn, config, "alice", "acme")
        assert aliases.revoke_alias(conn, "alice", alias.id) is True
        assert aliases.revoke_alias(conn, "alice", alias.id) is False
        kept = aliases.get_alias_by_address(conn, alias.alias)
        assert kept.status == "revoked" and kept.revoked_at

    def test_restoring_is_the_owners_and_brings_the_same_alias_back(self, conn, config):
        alias = aliases.mint_alias(conn, config, "alice", "acme")
        assert aliases.restore_alias(conn, config, "alice", alias.id) is False
        aliases.revoke_alias(conn, "alice", alias.id)
        assert aliases.restore_alias(conn, config, "bob", alias.id) is False
        assert aliases.restore_alias(conn, config, "alice", alias.id) is True
        assert aliases.get_alias_by_address(conn, alias.alias) == alias

    def test_restoring_counts_against_the_limit(self, conn, config):
        config.email.alias.max_aliases_per_user = 1
        first = aliases.mint_alias(conn, config, "alice", "acme")
        aliases.revoke_alias(conn, "alice", first.id)
        second = aliases.mint_alias(conn, config, "alice", "other")
        with pytest.raises(aliases.AliasRefused) as refused:
            aliases.restore_alias(conn, config, "alice", first.id)
        assert refused.value.reason == "limit"
        aliases.revoke_alias(conn, "alice", second.id)
        assert aliases.restore_alias(conn, config, "alice", first.id) is True

    def test_restoring_with_the_mode_off_is_refused(self, conn, config):
        alias = aliases.mint_alias(conn, config, "alice", "acme")
        aliases.revoke_alias(conn, "alice", alias.id)
        config.email.catchall_domain = False
        with pytest.raises(aliases.AliasRefused) as refused:
            aliases.restore_alias(conn, config, "alice", alias.id)
        assert refused.value.reason == "catchall_off"

    @pytest.mark.parametrize("status", ["reserved", "live", "revoked"])
    def test_a_signup_alias_is_turned_neither_off_nor_on_by_hand(self, conn, config, status):
        """Its credential does both: Istota would go on using an address that takes no mail."""
        alias = aliases.mint_alias(conn, config, "alice", "acme")
        conn.execute("UPDATE email_aliases SET purpose = 'signup', status = ?", (status,))
        for change in (lambda: aliases.revoke_alias(conn, "alice", alias.id),
                       lambda: aliases.restore_alias(conn, config, "alice", alias.id)):
            with pytest.raises(aliases.AliasRefused) as refused:
                change()
            assert refused.value.reason == "signup_alias"
        assert aliases.revoke_alias(conn, "bob", alias.id) is False
        assert aliases.get_alias_by_address(conn, alias.alias).status == status

    def test_one_alias_is_found_by_its_address_for_its_owner_alone(self, conn, config):
        alias = aliases.mint_alias(conn, config, "alice", "acme")
        assert aliases.get_own_alias(conn, "alice", f" {alias.alias.upper()} ") == alias
        assert aliases.get_own_alias(conn, "bob", alias.alias) is None

    def test_the_domains_that_wrote_are_the_owners_newest_first(self, conn, config):
        first = aliases.mint_alias(conn, config, "alice", "acme")
        second = aliases.mint_alias(conn, config, "alice", "other")
        for alias, sender in ((first, "a@One.example"), (first, "a@two.example"),
                              (second, "a@three.example"), (first, "b@one.example"),
                              (first, "no address")):
            _file(conn, config, alias, sender=sender)
        assert aliases.sender_domains(conn, "alice") == {
            first.id: ["one.example", "two.example"], second.id: ["three.example"]}
        assert aliases.sender_domains(conn, "bob") == {}


class TestFiling:
    def test_a_message_is_filed_and_counted(self, conn, config):
        alias = aliases.mint_alias(conn, config, "alice", "acme")
        message_id = _file(
            conn, config, alias, message_id="<m1@acme.example>", references="<m0@acme.example>",
            reply_to="help@acme.example",
        )
        message, = aliases.list_messages(conn, "alice", alias.id)
        assert message.id == message_id
        assert (message.sender_email, message.sender_domain) == (
            "no-reply@Mail.Acme.example", "mail.acme.example")
        assert (message.user_id, message.subject, message.body) == (
            "alice", "Your receipt", "Thanks for the order.")
        assert (message.message_id, message.references, message.reply_to) == (
            "<m1@acme.example>", "<m0@acme.example>", "help@acme.example")
        after = aliases.get_alias_by_address(conn, alias.alias)
        assert after.received_count == 1 and after.last_received_at

    def test_the_store_commits_nothing(self, config):
        with db.get_db(config.db_path) as conn:
            alias = aliases.mint_alias(conn, config, "alice", "acme")
            conn.commit()
            _file(conn, config, alias)
            conn.rollback()
            assert aliases.list_messages(conn, "alice", alias.id) == []
            assert aliases.get_alias_by_address(conn, alias.alias).received_count == 0

    def test_the_oldest_goes_when_the_alias_is_full(self, conn, config):
        config.email.alias.max_filed_per_alias = 3
        alias = aliases.mint_alias(conn, config, "alice", "acme")
        other = aliases.mint_alias(conn, config, "alice", "other")
        kept = _file(conn, config, other)
        for n in range(5):
            _age(conn, _file(conn, config, alias, subject=f"mail {n}"), "-2 hours")
        assert [m.subject for m in aliases.list_messages(conn, "alice", alias.id)] == [
            "mail 4", "mail 3", "mail 2"]
        assert [m.id for m in aliases.list_messages(conn, "alice", other.id)] == [kept]
        assert aliases.get_alias_by_address(conn, alias.alias).received_count == 5

    def test_over_the_hourly_cap_a_message_is_counted_and_not_filed(self, conn, config, caplog):
        config.email.alias.max_filed_per_alias_per_hour = 2
        alias = aliases.mint_alias(conn, config, "alice", "acme")
        first = _file(conn, config, alias)
        assert _file(conn, config, alias)
        with caplog.at_level(logging.INFO, logger="istota.mail.aliases"):
            assert _file(conn, config, alias, body="a private body") is None
        assert alias.alias in caplog.text and "a private body" not in caplog.text
        assert len(aliases.list_messages(conn, "alice", alias.id)) == 2
        assert aliases.get_alias_by_address(conn, alias.alias).received_count == 3
        _age(conn, first, "-61 minutes")
        assert _file(conn, config, alias)

    def test_a_small_store_does_not_lift_the_hourly_cap(self, conn, config):
        """The cap counts rows, and the store deletes the ones over its size."""
        config.email.alias.max_filed_per_alias = 2
        alias = aliases.mint_alias(conn, config, "alice", "acme")
        assert [_file(conn, config, alias) is None for _ in range(4)] == [False, False, True, True]

    def test_a_long_body_keeps_its_head_and_its_tail(self, conn, config):
        config.email.alias.max_body_chars = 400
        alias = aliases.mint_alias(conn, config, "alice", "acme")
        _file(conn, config, alias, body="Hello Alice." + "x" * 5000 + "https://acme.example/confirm")
        body = aliases.list_messages(conn, "alice", alias.id)[0].body
        assert len(body) <= 400
        assert body.startswith("Hello Alice.") and body.endswith("https://acme.example/confirm")
        assert "truncated" in body

    def test_hostile_headers_are_bounded_and_storable(self, conn, config):
        alias = aliases.mint_alias(conn, config, "alice", "acme")
        _file(
            conn, config, alias, sender="not an address", subject="\ud800" + "s" * 100_000,
            body="\udcff", message_id="<" + "m" * 100_000 + ">", references="r" * 100_000,
        )
        message, = aliases.list_messages(conn, "alice", alias.id)
        assert message.sender_domain == ""
        assert len(message.subject) < 5000
        # A clipped id would thread on nothing.
        assert (message.message_id, message.references) == (None, None)


class TestRetention:
    def test_an_old_body_is_blanked_and_its_row_kept(self, conn, config):
        alias = aliases.mint_alias(conn, config, "alice", "acme")
        old, new = _file(conn, config, alias), _file(conn, config, alias)
        _age(conn, old, "-15 days")
        assert aliases.prune_bodies(conn, 14) == 1
        messages = {m.id: m for m in aliases.list_messages(conn, "alice", alias.id)}
        assert messages[old].body is None and messages[old].body_blanked_at
        assert messages[old].subject == "Your receipt"
        assert messages[new].body and messages[new].body_blanked_at is None
        assert aliases.prune_bodies(conn, 14) == 0

    @pytest.mark.parametrize("catchall", [True, False])
    def test_the_cleanup_tick_does_it_with_the_mode_on_or_off(self, config, catchall):
        with db.get_db(config.db_path) as conn:
            alias = aliases.mint_alias(conn, config, "alice", "acme")
            old, new = _file(conn, config, alias), _file(conn, config, alias)
            _age(conn, old, "-4 days")
            _age(conn, new, "-2 days")
        config.email.enabled = False  # no mailbox to clean up
        config.email.signup_body_retention_days = 3
        config.email.catchall_domain = catchall
        run_cleanup_checks(config)
        with db.get_db(config.db_path) as conn:
            kept = {m.id: m.body for m in aliases.list_messages(conn, "alice", alias.id)}
        assert kept == {old: None, new: "Thanks for the order."}


class TestTheSignupAlias:
    """The credential path's own: reserved, then live or gone with the credential."""

    def test_it_is_reserved_until_its_credential_is_stored(self, conn, config):
        reserved = aliases.reserve_signup(conn, config, "alice", "acme")
        assert (reserved.purpose, reserved.service, reserved.status, reserved.window_opened_at) == (
            "signup", "acme", "reserved", None)
        assert "alice" not in reserved.alias and "acme" not in reserved.alias
        assert aliases.activate_signup(conn, reserved) is True
        live = aliases.get_alias_by_address(conn, reserved.alias)
        assert live.status == "live" and live.window_opened_at
        assert aliases.activate_signup(conn, reserved) is False

    def test_cancelling_takes_a_reservation_and_never_a_live_alias(self, conn, config):
        reserved = aliases.reserve_signup(conn, config, "alice", "acme")
        aliases.cancel_signup(conn, reserved)
        assert aliases.list_aliases(conn, "alice") == []
        reserved = aliases.reserve_signup(conn, config, "alice", "acme")
        aliases.activate_signup(conn, reserved)
        aliases.cancel_signup(conn, reserved)
        assert aliases.get_alias_by_address(conn, reserved.alias).status == "live"

    @pytest.mark.parametrize("live", [True, False])
    def test_a_second_for_the_same_service_is_refused_by_name(self, conn, config, live):
        first = aliases.reserve_signup(conn, config, "alice", "acme")
        if live:
            aliases.activate_signup(conn, first)
        with pytest.raises(aliases.AliasRefused) as refused:
            aliases.reserve_signup(conn, config, "alice", "acme")
        assert refused.value.reason == "signup_exists"
        assert aliases.reserve_signup(conn, config, "alice", "other").service == "other"
        assert aliases.reserve_signup(conn, config, "bob", "acme").user_id == "bob"

    def test_it_counts_against_the_users_limit(self, conn, config):
        config.email.alias.max_aliases_per_user = 1
        aliases.mint_alias(conn, config, "alice", "shop")
        with pytest.raises(aliases.AliasRefused) as refused:
            aliases.reserve_signup(conn, config, "alice", "acme")
        assert refused.value.reason == "limit"
        assert len(aliases.list_aliases(conn, "alice")) == 1

    def test_the_mode_off_makes_none(self, conn, config):
        config.email.catchall_domain = False
        with pytest.raises(aliases.AliasRefused) as refused:
            aliases.reserve_signup(conn, config, "alice", "acme")
        assert refused.value.reason == "catchall_off"

    def test_ending_one_leaves_the_users_other_aliases(self, conn, config):
        signup = aliases.reserve_signup(conn, config, "alice", "acme")
        aliases.activate_signup(conn, signup)
        kept = [aliases.mint_alias(conn, config, "alice", "acme"),
                aliases.reserve_signup(conn, config, "alice", "other"),
                aliases.reserve_signup(conn, config, "bob", "acme")]
        assert aliases.end_signup(conn, "alice", "acme") is True
        ended = aliases.get_alias_by_address(conn, signup.alias)
        assert ended.status == "revoked" and ended.revoked_at
        assert [aliases.get_alias_by_address(conn, a.alias) for a in kept] == kept
        assert aliases.end_signup(conn, "alice", "acme") is False

    def _left_behind(self, conn, config, service, minutes):
        alias = aliases.reserve_signup(conn, config, "alice", service)
        conn.execute("UPDATE email_aliases SET created_at = datetime('now', ?) WHERE id = ?",
                     (f"-{minutes} minutes", alias.id))
        return alias

    def test_a_reservation_a_dead_process_left_gives_way_to_the_next(self, conn, config):
        old = self._left_behind(conn, config, "acme", 6)
        new = aliases.reserve_signup(conn, config, "alice", "acme")
        assert aliases.list_aliases(conn, "alice") == [new] and new.alias != old.alias

    @pytest.mark.parametrize("catchall", [True, False])
    def test_the_cleanup_tick_drops_only_old_reservations(self, config, catchall):
        with db.get_db(config.db_path) as conn:
            self._left_behind(conn, config, "old", 6)
            recent = self._left_behind(conn, config, "recent", 4)
            live = self._left_behind(conn, config, "live", 6)
            aliases.activate_signup(conn, live)
        config.email.enabled = False  # no mailbox to clean up
        config.email.catchall_domain = catchall
        run_cleanup_checks(config)
        with db.get_db(config.db_path) as conn:
            kept = {a.alias for a in aliases.list_aliases(conn, "alice")}
        assert kept == {recent.alias, live.alias}


class TestTheNotice:
    """What the bell keeps of a filed mail. The poll's half is in
    `test_email_alias_routing.py`."""

    def _notice(self, conn, config, alias, *, sign_in=False, **mail):
        message = aliases.get_message(conn, alias.user_id, _file(conn, config, alias, **mail))
        result = task_alert.write_alias_mail(conn, alias, message, sign_in=sign_in)
        [row] = conn.execute(
            "SELECT * FROM notifications WHERE id = ?", (result.notification_id,)).fetchall()
        return row, result

    @pytest.mark.parametrize("label, named", [
        ("Corner shop", "Corner shop"), (None, "acme"), ("[]()", "acme"), ("L" * 200, "L" * 60)])
    def test_the_title_begins_with_what_the_alias_is_for(self, conn, config, label, named):
        alias = aliases.mint_alias(conn, config, "alice", "acme", label=label)
        row, _ = self._notice(conn, config, alias)
        assert row["title"].startswith(f"{named}: ")
        assert len(row["title"]) < 160

    def test_long_senders_and_subjects_leave_room_for_the_rest(self, conn, config):
        alias = aliases.mint_alias(conn, config, "alice", "acme")
        row, _ = self._notice(
            conn, config, alias, sender="s" * 3000 + "@acme.example", subject="t" * 3000)
        assert "Subject: ttt" in row["body"]
        assert alias.alias in row["body"]

    def test_a_mail_without_a_subject_says_so(self, conn, config):
        alias = aliases.mint_alias(conn, config, "alice", "acme")
        row, _ = self._notice(conn, config, alias, subject=None)
        assert "Subject: none" in row["body"]

    def test_every_message_is_a_row_of_its_own(self, conn, config):
        """One that shared a row with an unread one would only raise its count,
        and no one would be told of it."""
        alias = aliases.mint_alias(conn, config, "alice", "acme")
        results = [self._notice(conn, config, alias)[1] for _ in range(3)]
        assert len({r.notification_id for r in results}) == 3
        assert all(r.deliver for r in results)

    def test_its_key_is_bounded_whatever_the_service(self, conn, config):
        key = task_alert.alias_mail_key("a:b\n" * 100, 7)
        assert key.startswith("alias-mail:7:") and key.count(":") == 2 and len(key) < 100

    def test_it_closes_when_it_is_seen(self, conn, config):
        alias = aliases.mint_alias(conn, config, "alice", "acme")
        row, _ = self._notice(conn, config, alias)
        store.mark_seen(conn, "alice", [(row["id"], row["updated_at"])])
        assert conn.execute(
            "SELECT state FROM notifications WHERE id = ?", (row["id"],)).fetchone()[0] == "resolved"

    def test_one_message_is_read_by_its_owner_alone(self, conn, config):
        alias = aliases.mint_alias(conn, config, "alice", "acme")
        message_id = _file(conn, config, alias)
        assert aliases.get_message(conn, "alice", message_id).alias_id == alias.id
        assert aliases.get_message(conn, "bob", message_id) is None
        assert aliases.get_message(conn, "alice", message_id + 1) is None


class TestTheTables:
    def _tables(self, conn):
        found = {}
        for table in ("email_aliases", "alias_messages"):
            found[table] = [tuple(row) for row in conn.execute(f"PRAGMA table_info({table})")]
            for row in conn.execute(f"PRAGMA index_list({table})").fetchall():
                columns = [tuple(c) for c in conn.execute(f'PRAGMA index_info("{row[1]}")')]
                found[row[1]] = (row[2], row[4], columns)
        return found

    def test_the_migration_and_the_schema_make_the_same_tables(self, conn):
        with sqlite3.connect(":memory:") as migrated:
            db._migrate_email_aliases(migrated)
            db._migrate_email_aliases(migrated)
            assert self._tables(migrated) == self._tables(conn)
        assert self._tables(conn)["email_aliases"]

    def test_a_table_from_before_feed_addresses_gains_the_token_and_its_index(self, tmp_path, conn):
        path = tmp_path / "released.db"
        with sqlite3.connect(path) as released:
            released.executescript("""
                CREATE TABLE email_aliases (
                    id INTEGER PRIMARY KEY, alias TEXT NOT NULL, user_id TEXT NOT NULL,
                    service TEXT NOT NULL, purpose TEXT NOT NULL DEFAULT 'notify',
                    status TEXT NOT NULL DEFAULT 'live', label TEXT,
                    created_at TEXT DEFAULT (datetime('now')), revoked_at TEXT,
                    window_opened_at TEXT, signup_task_id INTEGER, last_received_at TEXT,
                    received_count INTEGER NOT NULL DEFAULT 0,
                    UNIQUE (alias), FOREIGN KEY (signup_task_id) REFERENCES tasks(id)
                );
                INSERT INTO email_aliases (alias, user_id, service) VALUES ('a@x.example', 'alice', 'shop');
            """)
        for _ in range(2):
            db.init_db(path)
        with db.get_db(path) as upgraded:
            assert self._tables(upgraded) == self._tables(conn)
            [kept] = aliases.list_aliases(upgraded, "alice")
        assert (kept.alias, kept.purpose, kept.feed_ref) == ("a@x.example", "notify", None)
        [(_, _, columns)] = [v for k, v in self._tables(conn).items() if k == "idx_email_aliases_feed_ref"]
        assert [c[2] for c in columns] == ["user_id", "feed_ref"]

    def test_one_open_signup_alias_per_user_and_service(self, conn):
        def insert(alias, user_id="alice", purpose="signup", status="live"):
            conn.execute(
                "INSERT INTO email_aliases (alias, user_id, service, purpose, status) "
                "VALUES (?, ?, 'acme', ?, ?)", (alias, user_id, purpose, status))

        insert("a@x.example")
        insert("b@x.example", user_id="bob")
        insert("c@x.example", purpose="notify")
        insert("d@x.example", status="revoked")
        with pytest.raises(sqlite3.IntegrityError):
            insert("e@x.example", status="reserved")
        # Two users cannot share an address.
        with pytest.raises(sqlite3.IntegrityError):
            insert("a@x.example", user_id="carla", purpose="notify")

    def test_the_dataclasses_are_the_columns(self, conn):
        from dataclasses import fields

        for table, row_type in (("email_aliases", aliases.Alias), ("alias_messages", aliases.AliasMessage)):
            columns = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
            assert [f.name for f in fields(row_type)] == columns


def test_catch_all_mode_is_opt_in(make_config):
    cfg = make_config()
    assert cfg.email.catchall_domain is False
    assert cfg.email.alias == EmailAliasConfig()


class TestTheServiceOfALabel:
    @pytest.mark.parametrize("label, service", [
        ("Shop", "shop"),
        ("  The New  Yorker! ", "the-new-yorker"),
        ("Café Zażółć", "cafe-zazoc"),
        ("a_b", "a-b"),
        ("Дом книги", "unnamed"),
        ("書店 24", "24"),
        ("★", "unnamed"),
        ("", "unnamed"),
        ("x" * 200, "x" * 64),
        ("x" * 63 + " yy", "x" * 63),
    ])
    def test_any_label_gives_one(self, conn, config, label, service):
        assert aliases.service_for_label(label) == service
        assert aliases.mint_alias(conn, config, "alice", service, label=label).service == service


class TestTheTextOfABody:
    @pytest.mark.parametrize("body", [
        "", "Hello\r\n  two  spaces *and* [a](b)", "<https://shop.example.com/a> is the link",
        "<alice@example.com> wrote:\n> hi", "<name> goes here", "1 < 2 and </b> later",
    ])
    def test_a_text_mail_stays_as_it_was_written(self, body):
        assert aliases.message_text(body) == body

    @pytest.mark.parametrize("start", [
        "<!DOCTYPE html>", "<html>", "\ufeff\n <div class='a'>", "<!-- x -->", "<br>", "<?xml version='1.0'?>",
    ])
    def test_an_html_mail_is_its_text(self, start):
        body = f"{start}<style>p {{}}</style><p>Your <b>code</b> is 1</p><script>alert(1)</script></div>"
        assert aliases.message_text(body) == "Your code is 1"

    def test_a_link_shows_where_it_goes(self):
        text = aliases.message_text(
            '<p><a href="https://evil.example.org/a_(b)?c=1&amp;d=2">https://bank.example.com</a> '
            '<a href="javascript:alert(1)">run</a> <a href="/settings">here</a> <img src="https://p.example.org/x"></p>')
        assert text == "https://bank.example.com (https://evil.example.org/a_%28b%29?c=1&d=2) run here"

    def test_a_body_of_images_is_read_in_time(self):
        # Ten seconds and more when each `<img` was searched for to the end of the body.
        started = time.monotonic()
        aliases.message_text("<p></p>" + "<img " * 13000)
        assert time.monotonic() - started < 3
