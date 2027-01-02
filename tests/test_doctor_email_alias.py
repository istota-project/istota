"""The checks of catch-all mode: `email.alias_config`, `.alias_recipient_header`, `.alias_volume`, `.alias_feeds`."""

from __future__ import annotations

import sqlite3

import pytest

from istota import db, doctor
from istota.config import Config, UserConfig, load_config
from istota.feeds import alias_mail
from istota.mail import aliases, domain_dns

DOMAIN = "bot.example.com"
NAMES = ("email.alias_config", "email.alias_recipient_header", "email.alias_volume", "email.alias_feeds")


@pytest.fixture
def config(tmp_path):
    config = Config(db_path=tmp_path / "istota.db", workspace_path=tmp_path / "workspace")
    config.email.enabled = True
    config.email.bot_email = f"istota@{DOMAIN}"
    config.email.catchall_domain = True
    config.users = {"alice": UserConfig(email_addresses=["alice@home.example"]), "bob": UserConfig()}
    db.init_db(config.db_path)
    return config


@pytest.fixture
def mx(monkeypatch):
    """Sets what DNS says about the bot's domain."""
    def answer(state, *hosts, cname=False):
        monkeypatch.setattr(
            domain_dns, "lookup_domain_mail", lambda _domain: domain_dns.DomainMail(state, hosts, cname))
    answer("mx", "mx.example.net")
    return answer


def _run(config, name, *, probe=True):
    (result,) = doctor.run_checks(config, probe=probe, only=[name])
    assert result.name == name and result.scope == doctor.DEPLOYMENT
    return result


def _mail(config, route, count=1, *, source="Delivered-To", age="-1 hour"):
    with db.get_db(config.db_path) as conn:
        start = conn.execute("SELECT COUNT(*) FROM processed_emails").fetchone()[0]
        for n in range(start, start + count):
            db.mark_email_processed(
                conn, email_id=str(n), sender_email="noreply@shop.example", subject="Your receipt",
                routing_method=route, uidvalidity=7, recipient=f"x7f2k9a3qm4p@{DOMAIN}",
                recipient_source=source)
            conn.execute(
                "UPDATE processed_emails SET processed_at = datetime('now', ?) WHERE email_id = ?",
                (age, str(n)))


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("key", ["enabled", "catchall_domain"])
def test_they_skip_without_the_mode(config, name, key):
    setattr(config.email, key, False)

    assert _run(config, name).status == doctor.SKIP


class TestConfig:
    @pytest.mark.parametrize("state, status, said", [
        (("mx", "mx.example.net"), doctor.OK, "mx.example.net"),
        (("failed",), doctor.OK, "could not be looked up"),
        (("none",), doctor.WARN, "no MX record"),
        (("no_mail",), doctor.WARN, "takes no mail"),
    ])
    def test_the_domains_mx(self, config, mx, state, status, said):
        mx(*state)

        result = _run(config, "email.alias_config")

        assert (result.status, said in result.detail) == (status, True)

    def test_a_cname_can_have_no_mx(self, config, mx):
        mx("none", cname=True)

        assert "CNAME" in _run(config, "email.alias_config").detail

    @pytest.mark.parametrize("host, status", [
        ("aspmx1.migadu.com", doctor.OK), ("mx.example.net", doctor.WARN),
    ])
    def test_the_mx_is_compared_with_the_chosen_provider(self, config, mx, host, status):
        config.email.provider = "migadu"
        mx("mx", host)

        result = _run(config, "email.alias_config")

        assert result.status == status and "Migadu" in result.detail

    def test_without_probing_no_name_is_looked_up(self, config, monkeypatch):
        monkeypatch.setattr(domain_dns, "lookup_domain_mail", lambda _domain: pytest.fail("looked up"))

        assert _run(config, "email.alias_config", probe=False).status == doctor.OK

    @pytest.mark.parametrize("user_id", ["istota", "abuse", "EXAMPLE\\carol", "istota+carol"])
    def test_it_names_a_user_who_keeps_the_plus_address(self, config, mx, user_id):
        config.users[user_id] = UserConfig()

        result = _run(config, "email.alias_config")

        assert result.status == doctor.WARN and repr(user_id) in result.detail
        assert "alice" not in result.detail

    def test_it_names_a_user_whose_own_address_is_at_the_domain(self, config, mx):
        config.users["bob"].email_addresses = [f"Bob.Reed@{DOMAIN}"]

        result = _run(config, "email.alias_config")

        assert result.status == doctor.WARN and "'bob'" in result.detail and "'alice'" not in result.detail

    @pytest.mark.parametrize("status", ["live", "revoked"])
    def test_it_names_a_user_whose_address_is_an_alias(self, config, mx, status):
        with db.get_db(config.db_path) as conn:
            alias = aliases.mint_alias(conn, config, "alice", "shop")
            conn.execute("UPDATE email_aliases SET status = ? WHERE id = ?", (status, alias.id))
        assert _run(config, "email.alias_config").status == doctor.OK
        user_id = alias.alias.partition("@")[0]
        config.users[user_id] = UserConfig()

        result = _run(config, "email.alias_config")

        assert result.status == doctor.WARN and user_id in result.detail and "alice" not in result.detail

    @pytest.mark.parametrize("age, status", [("-1 hour", doctor.WARN), ("-2 days", doctor.OK)])
    def test_mail_to_a_reserved_address_in_the_last_day(self, config, mx, age, status):
        _mail(config, "reserved", 2, age=age)

        assert _run(config, "email.alias_config").status == status

    def test_a_database_without_the_tables_is_said_and_nothing_raises(self, config, mx):
        with sqlite3.connect(config.db_path) as conn:
            conn.execute("DROP TABLE email_aliases")

        assert "OperationalError" in _run(config, "email.alias_config").detail

    @pytest.mark.parametrize("lines, said", [
        (f'bot_email = "istota@{DOMAIN}"\nsend_as = "full"', "it needs catchall_domain"),
        (f'bot_email = "istota@{DOMAIN}"\ncatchall_domain = true\nsend_as = "some"', "not known"),
        ("catchall_domain = true", "bot_email has no domain"),
    ])
    def test_a_setting_the_loader_read_as_off(self, tmp_path, mx, lines, said):
        path = tmp_path / "config.toml"
        path.write_text(f'db_path = "{tmp_path / "none.db"}"\n[email]\nenabled = true\n{lines}\n')

        result = _run(load_config(path), "email.alias_config")

        assert result.status == doctor.WARN and said in result.detail and result.remedy


class TestRecipientHeader:
    NAME = "email.alias_recipient_header"

    def test_it_names_the_header_that_carried_the_alias(self, config):
        _mail(config, "alias", 3, source="X-Original-To")
        _mail(config, "alias_unknown", 1, source="to_cc")

        result = _run(config, self.NAME)

        assert result.status == doctor.OK
        assert "X-Original-To (3)" in result.detail and "1 named it only in To or Cc" in result.detail

    def test_it_warns_when_to_and_cc_did_all_the_work(self, config):
        _mail(config, "alias", 2, source="to_cc")

        result = _run(config, self.NAME)

        assert result.status == doctor.WARN and "istota email probe" in result.remedy

    def test_only_recent_mail_counts(self, config):
        _mail(config, "alias", 3)
        _mail(config, "alias", doctor._ALIAS_RECENT_MAILS, source="to_cc")

        assert _run(config, self.NAME).status == doctor.WARN

    def test_other_mail_says_nothing(self, config):
        _mail(config, "plus_address")
        _mail(config, "alias", age="-40 days")

        assert _run(config, self.NAME).status == doctor.SKIP


class TestVolume:
    NAME = "email.alias_volume"

    def test_the_counts_are_of_one_day(self, config):
        _mail(config, "alias", 4)
        _mail(config, "alias_revoked", 2)
        _mail(config, "alias_orphaned", 1)
        _mail(config, "alias_unknown", 5)
        _mail(config, "alias", 9, age="-2 days")

        result = _run(config, self.NAME)

        assert result.status == doctor.OK
        assert "4 mail(s) to aliases in use, 3 to aliases turned off, 5 to addresses nobody has" in result.detail

    def test_none_at_all_points_at_the_probe(self, config):
        result = _run(config, self.NAME)

        assert result.status == doctor.OK and "istota email probe" in result.detail

    def test_mail_over_an_aliass_limit_warns(self, config):
        _mail(config, "alias_throttled")

        assert "max_filed_per_alias_per_hour" in _run(config, self.NAME).remedy

    def test_a_flood_warns(self, config, monkeypatch):
        monkeypatch.setattr(doctor, "_ALIAS_FLOOD_PER_DAY", 5)
        _mail(config, "alias_unknown", 5)

        assert _run(config, self.NAME).status == doctor.WARN


def _feed_address(config, user_id="alice", name="Projects"):
    return alias_mail.create_source(
        config, user_id, name=name, category_id=None, group_by="sender",
        skip_auth=True, skip_transactional=True)


def _lose_feeds(config, user_id="alice"):
    """The user's feeds.db is made anew, as after a restore from before the source."""
    for part in config.module_db_path(user_id, "feeds").parent.iterdir():
        part.unlink()


class TestFeeds:
    NAME = "email.alias_feeds"

    def test_an_address_with_its_source_is_fine(self, config):
        assert _run(config, self.NAME).status == doctor.OK
        _feed_address(config)
        bobs = _feed_address(config, "bob")[1]

        result = _run(config, self.NAME)

        assert result.status == doctor.OK and "2 address(es)" in result.detail
        assert bobs.alias not in result.detail

    def test_it_names_whose_source_is_gone_and_how_many(self, config):
        for name in ("Projects", "Bugs"):
            _feed_address(config, name=name)
        _feed_address(config, "bob")
        _lose_feeds(config)

        result = _run(config, self.NAME)

        assert result.status == doctor.WARN and "2 address(es) of user 'alice'" in result.detail
        assert "bob" not in result.detail

        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE email_aliases SET status = 'revoked' WHERE user_id = 'alice'")
        assert _run(config, self.NAME).status == doctor.OK

    def test_it_names_a_user_with_feeds_off(self, config):
        _feed_address(config)
        config.users["alice"].disabled_modules = ["feeds"]

        result = _run(config, self.NAME)

        assert result.status == doctor.WARN and "Feeds off" in result.detail and "'alice'" in result.detail

    @pytest.mark.parametrize("age, status", [("-1 hour", doctor.WARN), ("-2 days", doctor.OK)])
    def test_mail_that_found_no_feeds_in_the_last_day(self, config, age, status):
        _mail(config, "alias_feed_unavailable", 3, age=age)

        result = _run(config, self.NAME)

        assert (result.status, "3 mail(s)" in result.detail) == (status, status == doctor.WARN)

    def test_feeds_that_cannot_be_read_are_said_and_nothing_raises(self, config):
        _feed_address(config)
        _lose_feeds(config)
        config.module_db_path("alice", "feeds").write_bytes(b"not a database" * 100)

        result = _run(config, self.NAME)

        assert result.status == doctor.WARN and "DatabaseError" in result.detail


def test_no_check_shows_an_address_or_a_sender(config, mx):
    for route in ("alias", "alias_unknown", "alias_revoked", "alias_throttled", "reserved"):
        _mail(config, route)
    _, lost = _feed_address(config)
    _lose_feeds(config)

    for name in NAMES:
        result = _run(config, name)
        for text in (result.detail, result.remedy):
            for secret in ("x7f2k9a3qm4p", "shop.example", lost.alias, lost.feed_ref):
                assert secret not in text
