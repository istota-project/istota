"""The provider list setup and the admin page show, and that it connects nothing."""

import ast
import json
import os
import tomllib
from pathlib import Path

import pytest

from istota import setup_wizard
from istota.config import config_from_document
from istota.config_mapper import collect_problems
from istota.mail.providers import (
    PROVIDER_IDS,
    PROVIDERS,
    UNSET,
    as_dicts,
    fields_after_choice,
    get_provider,
    mx_matches,
)
from istota.setup_wizard import ContainerAnswers

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = REPO_ROOT / "web/src/lib/mail/mailProviders.fixture.json"
SERVERS = ("imap_host", "imap_port", "imap_security", "smtp_host", "smtp_port", "smtp_security")

_BY_ID = pytest.mark.parametrize("provider", PROVIDERS, ids=[p.id or "other" for p in PROVIDERS])


class TestTheRecords:
    def test_the_ids(self):
        assert PROVIDER_IDS == (
            "self_hosted", "purelymail", "migadu", "fastmail", "google_workspace", "gmail", "",
        )
        assert get_provider("nobody") is None

    @_BY_ID
    def test_servers_are_complete_or_explicitly_absent(self, provider):
        values = [getattr(provider, name) for name in SERVERS]
        if provider.id in ("", "self_hosted"):
            assert values == [None] * 6
        else:
            assert None not in values

    @_BY_ID
    def test_the_port_says_the_security_setup_will_use(self, provider):
        """Setup writes the port and leaves the security keys blank."""
        if provider.imap_port:
            assert (provider.imap_port, provider.imap_security) == (993, "tls")
            assert (provider.smtp_port, provider.smtp_security) == (465, "tls")

    @_BY_ID
    def test_capabilities_and_links(self, provider):
        assert {provider.catch_all, provider.subdomain, provider.send_as} <= {"yes", "no", "unknown"}
        links = [provider.website, *(step.link for step in provider.steps)]
        assert all(link.startswith("https://") for link in links if link)
        assert bool(provider.website) == bool(provider.id)

    @_BY_ID
    def test_the_steps(self, provider):
        steps = {step.id: step for step in provider.steps}
        assert len(steps) == len(provider.steps) and "mailbox" in steps and "spam" in steps
        assert {i for i, step in steps.items() if step.catchall_only} == {"catch_all", "send_as"} & set(steps)
        # Every provider that can hold the domain says how, up to the catch-all.
        assert ({"domain", "dns", "catch_all", "send_as"} <= set(steps)) is provider.own_domain

    def test_what_the_table_leaves_open_is_unknown(self):
        assert {p.id: (p.catch_all, p.subdomain, p.send_as) for p in PROVIDERS} == {
            "self_hosted": ("yes", "yes", "unknown"),
            "purelymail": ("yes", "unknown", "unknown"),
            "migadu": ("yes", "unknown", "yes"),
            "fastmail": ("yes", "unknown", "unknown"),
            "google_workspace": ("yes", "unknown", "unknown"),
            "gmail": ("no", "no", "no"),
            "": ("unknown", "unknown", "unknown"),
        }

    def test_no_price_is_given(self):
        text = json.dumps(as_dicts())
        assert "$" not in text and "€" not in text and "a year" not in text

    def test_mx_hosts_are_compared_by_their_owner(self):
        assert mx_matches(get_provider("google_workspace"), ["ASPMX.L.GOOGLE.COM."])
        assert mx_matches(get_provider("fastmail"), ["mx.example.net", "us1-smtp.messagingengine.com"])
        assert not mx_matches(get_provider("migadu"), ["migadu.com.example.net"])
        assert not mx_matches(get_provider(""), ["mx.example.net"])

    def test_the_frontends_copy_is_current(self):
        """`ISTOTA_UPDATE_GOLDEN=1` writes it again."""
        wanted = json.dumps(as_dicts(), indent=2, ensure_ascii=False) + "\n"
        if os.environ.get("ISTOTA_UPDATE_GOLDEN"):
            FIXTURE.parent.mkdir(parents=True, exist_ok=True)
            FIXTURE.write_text(wanted)
        assert FIXTURE.read_text() == wanted


class TestChoosing:
    def test_it_fills_the_servers_in(self):
        assert fields_after_choice("", "purelymail", UNSET) == {
            "imap_host": "imap.purelymail.com", "imap_port": 993,
            "smtp_host": "smtp.purelymail.com", "smtp_port": 465, "authserv_id": "",
        }
        assert fields_after_choice("", "google_workspace", UNSET)["authserv_id"] == "mx.google.com"

    def test_another_choice_empties_only_what_the_last_one_filled(self):
        google = fields_after_choice("", "google_workspace", UNSET)
        assert fields_after_choice("google_workspace", "", google) == UNSET
        typed = {**google, "smtp_host": "smtp.example.net", "smtp_port": 2525}
        assert fields_after_choice("google_workspace", "self_hosted", typed) == {
            **UNSET, "smtp_host": "smtp.example.net", "smtp_port": 2525,
        }

    @pytest.mark.parametrize("chosen", ["", "self_hosted", "from_a_later_release"])
    def test_a_choice_that_knows_no_servers_leaves_typed_ones(self, chosen):
        typed = {"imap_host": "mail.example.net", "imap_port": 1993, "smtp_host": "mail.example.net",
                 "smtp_port": 587, "authserv_id": "mx.example.net"}
        assert fields_after_choice("", chosen, typed) == typed

    def test_the_same_choice_changes_nothing(self):
        typed = {**UNSET, "imap_host": "mail.example.net"}
        assert fields_after_choice("migadu", "migadu", typed) == typed


class TestSetupWritesOneTable:
    @staticmethod
    def _table(a: ContainerAnswers) -> dict:
        return tomllib.loads(setup_wizard.render_container_config(a, inline_credentials=True))["email"]

    @_BY_ID
    def test_the_wizard_and_the_web_setup_agree(self, provider, monkeypatch):
        from types import SimpleNamespace

        monkeypatch.setenv("ISTOTA_EMAIL_IMAP_PASSWORD", "imap-pass")
        servers = {} if provider.imap_host else {"imap_host": "mail.example.net", "imap_port": 1993}
        terminal = setup_wizard.collect_container_answers(
            SimpleNamespace(
                yes=True, user="alice", hostname="localhost", brain="claude_code", email=True,
                email_provider=provider.id or "other", imap_user="istota@bot.example.com", **servers,
            ),
            input_fn=None, out=lambda _line: None, getpass_fn=None,
        )
        web = setup_wizard.answers_from_payload({
            "user_id": "alice", "email_enabled": True, "email_provider": provider.id,
            "imap_user": "istota@bot.example.com", "imap_password": "imap-pass", **servers,
        })
        table = self._table(terminal)
        assert table == self._table(web)
        assert table.get("provider", "") == provider.id
        for name in ("imap_host", "imap_port", "smtp_host", "smtp_port"):
            if getattr(provider, name) is not None:
                assert table[name] == getattr(provider, name)

    def test_the_pages_whole_payload_makes_the_same_table(self):
        """The page fills the fields in itself and sends all of them."""
        filled = fields_after_choice("", "migadu", UNSET)
        payload = {
            "user_id": "alice", "email_enabled": True, "email_provider": "migadu",
            "imap_user": "istota@bot.example.com", "imap_password": "x",
        }
        assert self._table(setup_wizard.answers_from_payload({**payload, **filled})) == self._table(
            setup_wizard.answers_from_payload(payload))


class TestTheSetting:
    @staticmethod
    def _load(email: dict):
        with collect_problems(log=False) as problems:
            config = config_from_document({"email": email})
        return config, problems

    def test_an_install_without_it_loads_and_connects_as_before(self):
        from istota.mail.support import get_email_config

        servers = {"enabled": True, "imap_host": "mail.example.net", "bot_email": "istota@bot.example.com"}
        plain, problems = self._load(servers)
        assert (plain.email.provider, problems) == ("", [])
        named, problems = self._load({**servers, "provider": "purelymail"})
        assert (named.email.provider, problems) == ("purelymail", [])
        # The choice names Purelymail and the connection still goes where the host says.
        assert get_email_config(named) == get_email_config(plain)

    def test_an_unknown_one_is_a_warning_and_nothing_more(self):
        config, problems = self._load({"provider": "from_a_later_release"})
        assert config.email.provider == "from_a_later_release"
        assert [(p["kind"], p["path"]) for p in problems] == [("warning", ("email", "provider"))]

    #: What may name the setting: its declaration, setup, the admin page and doctor.
    MAY_READ = {
        "config.py", "setup_wizard.py", "cli.py", "webui/setup_app.py", "webui/admin_config_view.py", "doctor.py",
    }

    @staticmethod
    def _reads(tree: ast.AST) -> bool:
        """Whether anything here reads `provider` off a value called `email`, or
        setup's `email_provider`."""
        def named(node, suffix: str) -> bool:
            name = getattr(node, "attr", None) or getattr(node, "id", None) or ""
            return name.lower().endswith(suffix)

        for node in ast.walk(tree):
            if isinstance(node, (ast.Attribute, ast.Name)) and named(node, "email_provider"):
                return True
            if isinstance(node, ast.Attribute) and node.attr == "provider" and (
                named(node.value, "email") or named(node.value, "email_config")
            ):
                return True
            if isinstance(node, ast.Constant) and node.value == "email.provider":
                return True
        return False

    def test_the_reader_check_sees_a_reader(self):
        for source in ("config.email.provider", "email_config.provider", "email.provider", "a.email_provider",
                       "get('email.provider')"):
            assert self._reads(ast.parse(source)), source
        assert not self._reads(ast.parse("config.vpn.provider; config.sms.provider"))

    def test_nothing_that_connects_reads_it(self):
        root = REPO_ROOT / "src/istota"
        readers = {
            path.relative_to(root).as_posix()
            for path in root.rglob("*.py")
            if self._reads(ast.parse(path.read_text(encoding="utf-8")))
        }
        assert {"config.py", "setup_wizard.py"} <= readers <= self.MAY_READ
