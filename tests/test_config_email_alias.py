"""`[email] catchall_domain` and `[email.alias]`: what a bad value becomes.

A bad value never fails the load, since `load_config` runs in the web app and
in every skill CLI too: it is replaced, towards the narrower behaviour, with a
warning. Where a value is entered it is refused instead, by the config editor,
`istota apply` and setup.
"""

import asyncio
import tomllib

import pytest

from istota import apply, setup_wizard
from istota.config import (
    Config,
    EmailAliasConfig,
    EmailConfig,
    config_from_document,
    load_config,
)
from istota.config_editor import edits, schema
from istota.config_editor.check import run_check
from istota.config_mapper import collect_problems
from istota.lib import toml_write
from tests.test_setup_container import _args

DEFAULT = EmailAliasConfig()
ON = {"enabled": True, "bot_email": "istota@bot.example.com", "catchall_domain": True}

#: The `[email]` table, the setting to read back, what it is read as, and the key at fault.
BAD = {
    "catch-all with email off": (
        {**ON, "enabled": False}, "catchall_domain", False, "email.catchall_domain"),
    "catch-all with no address": (
        {"enabled": True, "catchall_domain": True}, "catchall_domain", False, "email.catchall_domain"),
    "catch-all with an address without a domain": (
        {**ON, "bot_email": "istota@"}, "catchall_domain", False, "email.catchall_domain"),
    "a short local part": (
        {**ON, "alias": {"local_part_length": 7}}, "alias.local_part_length", 12,
        "email.alias.local_part_length"),
    "a local part no address can have": (
        {**ON, "alias": {"local_part_length": 65}}, "alias.local_part_length", 12,
        "email.alias.local_part_length"),
    "the bot's own name reserved": (
        {**ON, "alias": {"reserved_local_parts": ["Abuse", "ISTOTA"]}}, "alias.reserved_local_parts",
        ["abuse"], "email.alias.reserved_local_parts"),
    "a reserved name that is an address": (
        {**ON, "alias": {"reserved_local_parts": ["abuse@bot.example.com", "abuse"]}},
        "alias.reserved_local_parts", ["abuse"], "email.alias.reserved_local_parts"),
    "no recipient header": (
        {**ON, "alias": {"recipient_headers": []}}, "alias.recipient_headers",
        DEFAULT.recipient_headers, "email.alias.recipient_headers"),
    "blank recipient headers": (
        {**ON, "alias": {"recipient_headers": ["", " "]}}, "alias.recipient_headers",
        DEFAULT.recipient_headers, "email.alias.recipient_headers"),
    "a recipient header that is no header name": (
        {**ON, "alias": {"recipient_headers": ["Delivered-To:", "Envelope-To"]}},
        "alias.recipient_headers", ["Envelope-To"], "email.alias.recipient_headers"),
    "nothing filed": (
        {**ON, "alias": {"max_filed_per_alias": 0}}, "alias.max_filed_per_alias", 200,
        "email.alias.max_filed_per_alias"),
    "nothing filed in an hour": (
        {**ON, "alias": {"max_filed_per_alias_per_hour": 0}}, "alias.max_filed_per_alias_per_hour", 30,
        "email.alias.max_filed_per_alias_per_hour"),
    "no body": (
        {**ON, "alias": {"max_body_chars": 0}}, "alias.max_body_chars", 65536,
        "email.alias.max_body_chars"),
    "a negative limit": (
        {**ON, "alias": {"max_aliases_per_user": -1}}, "alias.max_aliases_per_user", 0,
        "email.alias.max_aliases_per_user"),
}
bad = pytest.mark.parametrize("email, setting, read_as, key", BAD.values(), ids=BAD)


def _value(email_config, dotted):
    for name in dotted.split("."):
        email_config = getattr(email_config, name)
    return email_config


class TestTheLoad:
    def test_the_settings_are_read(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text(toml_write.dumps({"email": {**ON, "alias": {
            "recipient_headers": [" Envelope-To ", "envelope-to"], "local_part_length": 16,
            "max_aliases_per_user": 5, "max_filed_per_alias": 6, "max_filed_per_alias_per_hour": 7,
            "max_body_chars": 8, "reserved_local_parts": ["Postmaster", "postmaster"],
        }}}))
        with collect_problems() as problems:
            email = load_config(path).email
        assert problems == []
        assert email.catchall_domain is True
        assert email.alias == EmailAliasConfig(
            recipient_headers=["Envelope-To"], local_part_length=16, max_aliases_per_user=5,
            max_filed_per_alias=6, max_filed_per_alias_per_hour=7, max_body_chars=8,
            reserved_local_parts=["postmaster"],
        )

    @bad
    def test_a_bad_value_loads_as_the_narrower_one_with_a_warning(
        self, tmp_path, caplog, email, setting, read_as, key,
    ):
        path = tmp_path / "config.toml"
        path.write_text(toml_write.dumps({"email": email}))
        with collect_problems() as problems:
            loaded = load_config(path).email
        assert _value(loaded, setting) == read_as
        assert {(p["kind"], ".".join(p["path"][:len(key.split("."))])) for p in problems} == {
            ("discarded", key)}
        assert key.rsplit(".", 1)[1] in caplog.text
        assert _value(config_from_document({"email": email}).email, setting) == read_as

    def test_a_default_reserved_name_the_bot_uses_is_no_problem(self):
        """The operator wrote neither key, so there is nothing to refuse."""
        with collect_problems() as problems:
            email = config_from_document(
                {"email": {"enabled": True, "bot_email": "Webmaster@bot.example.com"}}).email
        assert problems == []
        assert "webmaster" not in email.alias.reserved_local_parts
        assert "abuse" in email.alias.reserved_local_parts

    @pytest.mark.parametrize("address, local, domain", [
        ("Istota@Bot.Example.COM", "istota", "bot.example.com"),
        ("", "", ""), ("istota", "", ""), ("@bot.example.com", "", ""), ("istota@", "", ""),
        ("Istota <istota@bot.example.com>", "", ""),
    ])
    def test_the_bots_domain_is_its_addresss(self, address, local, domain):
        email = EmailConfig(bot_email=address)
        assert (email.bot_local_part, email.bot_domain) == (local, domain)


class TestWhereItIsEntered:
    @bad
    def test_apply_refuses_it(self, email, setting, read_as, key):
        document = {"email": {**email, "confirm_sender_match": "gate"}}
        with pytest.raises(apply.PlanError) as refused:
            apply.validate_config(document)
        assert key.rsplit(".", 1)[1] in str(refused.value)
        path = key.split(".")
        assert [p["path"][:len(path)] for p in apply.collect(document).blocking][0] == path

    def test_the_editor_refuses_it_through_the_real_check(self, tmp_path):
        current = toml_write.dumps({"email": {
            "enabled": True, "bot_email": "istota@bot.example.com", "confirm_sender_match": "gate"}})

        def preview(*ops):
            config = Config()
            config.db_path = tmp_path / "none.db"
            return asyncio.run(edits.preview(
                current, {"ops": [{"op": "set", "path": path, "value": value} for path, value in ops]},
                config=config, acting_admin="alice", run_check=run_check, environ={},
            ))

        refused = preview((["email", "catchall_domain"], True), (["email", "alias", "local_part_length"], 4))
        assert refused.blocked
        assert [p["path"] for p in refused.blocking] == [["email", "alias", "local_part_length"]]
        allowed = preview((["email", "catchall_domain"], True), (["email", "alias", "local_part_length"], 9))
        assert not allowed.blocked, (allowed.errors, allowed.blocking)
        assert allowed.risky_keys == ["email.catchall_domain"]

    def test_the_editor_has_a_control_for_each(self):
        assert schema.editor_kind(("email", "catchall_domain"), bool, False) == "bool"
        for name, field in EmailAliasConfig.__dataclass_fields__.items():
            kind = "list" if field.type == list[str] else "int"
            assert schema.editor_kind(("email", "alias", name), field.type, getattr(DEFAULT, name)) == kind

    @bad
    def test_setup_refuses_to_run_again_over_it(self, tmp_path, monkeypatch, email, setting, read_as, key):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "not-a-real-key")
        setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None)
        path = tmp_path / "data" / "config" / "config.toml"
        document = tomllib.loads(path.read_text())
        document["email"] = email
        path.write_text(toml_write.dumps(document))
        before = path.read_bytes()

        with pytest.raises(setup_wizard.SetupError, match=key.rsplit(".", 1)[1]):
            setup_wizard.run_setup(_args(tmp_path, force=True, brain=None), out=lambda *_: None)

        assert path.read_bytes() == before

    def test_setup_runs_again_over_good_ones(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "not-a-real-key")
        setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None)
        path = tmp_path / "data" / "config" / "config.toml"
        document = tomllib.loads(path.read_text())
        document["email"] = {**ON, "alias": {"local_part_length": 16}}
        path.write_text(toml_write.dumps(document))
        assert setup_wizard.run_setup(_args(tmp_path, force=True, brain=None), out=lambda *_: None) == 0
