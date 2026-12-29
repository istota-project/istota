"""The address a user can mail the bot at, and is shown as theirs."""

import pytest

from istota.config import Config
from istota.mail.support import per_user_address, plus_address


def _config(*, enabled=True, bot_email="istota@bot.example.com"):
    config = Config()
    config.email.enabled = enabled
    config.email.bot_email = bot_email
    return config


class TestPerUserAddress:
    def test_builds_plus_address_from_bot_email(self):
        assert per_user_address(_config(), "alice") == "istota+alice@bot.example.com"

    def test_none_when_email_disabled(self):
        assert per_user_address(_config(enabled=False), "alice") is None

    @pytest.mark.parametrize("bot_email", ["", "not-an-address", "@nolocal.com", "nodomain@"])
    def test_none_when_bot_email_unusable(self, bot_email):
        assert per_user_address(_config(bot_email=bot_email), "alice") is None

    def test_none_without_a_user_id(self):
        assert per_user_address(_config(), "") is None

    def test_plus_in_the_local_part_is_kept(self):
        # A bot_email that already carries a tag would otherwise produce a
        # second '+', which no MTA routes back to us.
        assert per_user_address(_config(bot_email="istota+bot@x.com"), "alice") is None


class TestInCatchAllMode:
    @pytest.fixture
    def config(self):
        config = _config(bot_email="Istota@Bot.example.com")
        config.email.catchall_domain = True
        return config

    @pytest.mark.parametrize("user_id", ["alice", "alice+work", "Alice"])
    def test_it_is_the_users_own_local_part(self, config, user_id):
        assert per_user_address(config, user_id) == f"{user_id}@bot.example.com"

    @pytest.mark.parametrize("user_id", ["DOMAIN\\alice", "alice smith", "Istota", "abuse"])
    def test_an_id_with_no_such_address_keeps_the_plus_form(self, config, user_id):
        assert per_user_address(config, user_id) == f"Istota+{user_id}@Bot.example.com"

    def test_the_plus_form_is_there_to_ask_for(self, config):
        assert plus_address(config, "alice") == "Istota+alice@Bot.example.com"

    def test_none_when_email_is_off_or_nobody_is_named(self, config):
        assert per_user_address(config, "") is None
        config.email.enabled = False
        assert per_user_address(config, "alice") is None

    def test_the_briefing_source_shows_it(self, config, db_path):
        from istota import db
        from istota.briefings.sources.my_email import list_accounts

        with db.get_db(db_path) as conn:
            assert list_accounts(config, conn, "alice")[0]["address"] == "alice@bot.example.com"
