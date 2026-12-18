"""A user's own outbound approval level (the mail-outbound-setting spec, Stage 2):
the authority tables, the self PUT, the Preferences GET and the default every
surface names.

Through the real HTTP seam, on the admin editor's fixtures. The floor check is
`coerce_profile_field`'s, shared with the admin PATCH, so a user and an admin
are refused the same values.
"""

from __future__ import annotations

import pytest

from istota import db, user_profiles
from istota.mail import outbound_policy

from .test_admin_user_api import URL as ADMIN_URL
from .test_admin_user_api import client, configured, session  # noqa: F401 -- shared web fixtures

PROFILE_URL = "/istota/api/settings/profile"
CHAT_CONFIG_URL = "/istota/api/chat/config"


def _install(configured, floor, default=""):  # noqa: F811
    configured._config.email.outbound_approval_floor = floor
    configured._config.email.outbound_approval_default = default


def _stored(configured, user="bob"):  # noqa: F811
    return user_profiles.get_profile(configured._config.db_path, user).outbound_approval


class TestTheAuthorityTables:
    def test_a_user_and_an_admin_both_write_it(self):
        assert "outbound_approval" in user_profiles.SELF_EDITABLE_FIELDS
        assert "outbound_approval" in user_profiles.ADMIN_EDITABLE_FIELDS


class TestTheResolver:
    def test_an_unset_value_resolves_to_the_install_default(self):
        from istota.config import Config

        config = Config()
        config.email.outbound_approval_floor = "off"
        config.email.outbound_approval_default = "untrusted"
        assert outbound_policy.install_default(config) == "untrusted"
        assert outbound_policy.resolve_policy(config, "") == "untrusted"
        assert outbound_policy.resolve_policy(config, "off") == "off"

    def test_the_default_is_the_floor_when_unset(self):
        from istota.config import Config

        config = Config()
        config.email.outbound_approval_floor = "all"
        assert outbound_policy.install_default(config) == "all"
        assert outbound_policy.resolve_policy(config, "untrusted") == "all"


class TestTheSelfPut:
    async def test_a_user_chooses_their_own_level(self, client, configured):  # noqa: F811
        _install(configured, "off", "untrusted")
        session(client, configured, "bob")
        response = await client.put(PROFILE_URL, json={"outbound_approval": "off"})
        assert response.status_code == 200, response.text
        assert _stored(configured) == "off"

    async def test_unset_goes_back_to_the_default(self, client, configured):  # noqa: F811
        user_profiles.update_profile(configured._config.db_path, "bob", outbound_approval="all")
        session(client, configured, "bob")
        response = await client.put(PROFILE_URL, json={"outbound_approval": ""})
        assert response.status_code == 200, response.text
        assert _stored(configured) == ""

    async def test_a_value_below_the_floor_is_refused(self, client, configured):  # noqa: F811
        _install(configured, "untrusted")
        session(client, configured, "bob")
        response = await client.put(PROFILE_URL, json={"outbound_approval": "off"})
        assert response.status_code == 400
        assert "floor" in response.json()["detail"]
        assert _stored(configured) == ""

    async def test_an_unknown_value_is_refused(self, client, configured):  # noqa: F811
        session(client, configured, "bob")
        response = await client.put(PROFILE_URL, json={"outbound_approval": "sometimes"})
        assert response.status_code == 400
        assert _stored(configured) == ""

    async def test_a_stored_value_below_the_floor_resubmitted_passes(
        self, client, configured,  # noqa: F811
    ):
        _install(configured, "untrusted")
        user_profiles.update_profile(configured._config.db_path, "bob", outbound_approval="off")
        session(client, configured, "bob")
        response = await client.put(
            PROFILE_URL, json={"outbound_approval": "off", "display_name": "B"},
        )
        assert response.status_code == 200, response.text

    async def test_a_managed_value_is_refused(self, client, configured):  # noqa: F811
        with db.get_db(configured._config.db_path) as conn:
            user_profiles.set_managed_fields(conn, "bob", ["outbound_approval"])
        session(client, configured, "bob")
        response = await client.put(PROFILE_URL, json={"outbound_approval": "all"})
        assert response.status_code == 409
        assert _stored(configured) == ""


class TestTheGet:
    async def test_it_offers_the_levels_at_or_above_the_floor(self, client, configured):  # noqa: F811
        _install(configured, "untrusted")
        session(client, configured, "bob")
        profile = (await client.get(PROFILE_URL)).json()["profile"]
        assert profile["outbound_approval"] == ""
        assert profile["outbound_approval_options"] == ["", "untrusted", "all"]
        assert profile["outbound_approval_floor"] == "untrusted"
        assert profile["outbound_approval_default"] == "untrusted"
        assert profile["outbound_approval_effective"] == "untrusted"

    async def test_unset_resolves_to_the_configured_default(self, client, configured):  # noqa: F811
        _install(configured, "off", "untrusted")
        session(client, configured, "bob")
        profile = (await client.get(PROFILE_URL)).json()["profile"]
        assert profile["outbound_approval_options"] == ["", "off", "untrusted", "all"]
        assert profile["outbound_approval_floor"] == "off"
        assert profile["outbound_approval_default"] == "untrusted"
        assert profile["outbound_approval_effective"] == "untrusted"

    async def test_a_saved_choice_is_what_the_next_read_resolves(self, client, configured):  # noqa: F811
        _install(configured, "off", "untrusted")
        session(client, configured, "bob")
        assert (await client.put(PROFILE_URL, json={"outbound_approval": "off"})).status_code == 200
        profile = (await client.get(PROFILE_URL)).json()["profile"]
        assert profile["outbound_approval"] == "off"
        assert profile["outbound_approval_effective"] == "off"

    async def test_a_stored_value_below_the_floor_reads_back_raised(
        self, client, configured,  # noqa: F811
    ):
        _install(configured, "untrusted")
        user_profiles.update_profile(configured._config.db_path, "bob", outbound_approval="off")
        session(client, configured, "bob")
        profile = (await client.get(PROFILE_URL)).json()["profile"]
        assert profile["outbound_approval"] == "off"
        assert "off" not in profile["outbound_approval_options"]
        assert profile["outbound_approval_effective"] == "untrusted"


class TestTheDefaultElsewhere:
    async def test_chat_config_names_the_default(self, client, configured):  # noqa: F811
        _install(configured, "off", "untrusted")
        body = (await client.get(CHAT_CONFIG_URL)).json()
        assert body["outbound_approval_floor"] == "off"
        assert body["outbound_approval_default"] == "untrusted"

    async def test_the_admin_options_name_the_default(self, client, configured):  # noqa: F811
        _install(configured, "untrusted", "all")
        options = (await client.get(ADMIN_URL + "/bob")).json()["options"]
        assert options["outbound_approval_floor"] == "untrusted"
        assert options["outbound_approval_default"] == "all"

    async def test_an_unset_default_is_named_as_the_floor(self, client, configured):  # noqa: F811
        _install(configured, "untrusted")
        options = (await client.get(ADMIN_URL + "/bob")).json()["options"]
        assert options["outbound_approval_default"] == "untrusted"


@pytest.fixture(autouse=True)
def _no_egress_limit(monkeypatch):
    monkeypatch.delenv("ISTOTA_EGRESS_LIMITED", raising=False)
