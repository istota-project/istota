"""Which domain the bot's mail can use: the MX lookup and the suggested address."""

import builtins

import dns.exception
import dns.name
import dns.resolver
import pytest

from istota.mail import domain_dns
from istota.mail.domain_dns import (
    DomainMail,
    bot_local_part,
    check_address_domain,
    describe,
    lookup_domain_mail,
    suggest_address,
)


def _refuse(name):
    raise AssertionError(f"looked {name} up")


def _suggest(answer, *, name="istota.example.com", provider="", tunnel="", bot_email="", bot_name="Istota"):
    lookup = answer if callable(answer) else (lambda _name: answer)
    return suggest_address(
        bot_email=bot_email, bot_name=bot_name, site_name=name, tunnel=tunnel,
        provider_id=provider, lookup=lookup,
    )


class _Record:
    def __init__(self, preference=0, exchange=""):
        self.preference, self.exchange = preference, dns.name.from_text(exchange)


def _resolver(monkeypatch, answers):
    """Stand in for the host's resolver; an exception in ``answers`` is raised."""
    asked = []

    class Resolver:
        def resolve(self, name, rdtype, *, search, lifetime):
            assert search is False and 0 < lifetime <= domain_dns.LOOKUP_SECONDS
            asked.append((str(name), rdtype))
            answer = answers.get(rdtype, dns.resolver.NoAnswer)
            if isinstance(answer, type):
                raise answer
            return answer

    monkeypatch.setattr(dns.resolver, "Resolver", Resolver)
    return asked


class TestSuggestion:
    """Each row of the design's table."""

    @pytest.mark.parametrize("name", ["istota.example.com", "example.com"])
    def test_a_public_name_with_no_mx_is_offered(self, name):
        got = _suggest(DomainMail("none"), name=name)
        assert (got["state"], got["address"], got["reason"]) == ("offer", f"istota@{name}", "own_name")

    def test_a_tunnel_decides_before_any_lookup(self):
        got = _suggest(_refuse, tunnel="cloudflare")
        assert (got["state"], got["address"]) == ("offer", "istota@mail.istota.example.com")
        assert got["reason"] == "tunnel"

    def test_a_tunnel_whose_name_answers_with_addresses(self, monkeypatch):
        # What Cloudflare says of a proxied CNAME: no CNAME, no MX, addresses.
        _resolver(monkeypatch, {"A": [_Record()]})
        common = dict(bot_email="", bot_name="Istota", site_name="istota.example.com", provider_id="",
                      lookup=lookup_domain_mail)
        assert suggest_address(tunnel="", **common)["address"] == "istota@istota.example.com"
        assert suggest_address(tunnel="cloudflare", **common)["address"] == "istota@mail.istota.example.com"

    def test_a_cname_gets_a_name_in_front(self):
        got = _suggest(DomainMail("mx", ("mx.example.net",), cname=True))
        assert (got["state"], got["address"], got["reason"]) == (
            "offer", "istota@mail.istota.example.com", "cname",
        )

    def test_an_mx_at_the_chosen_provider(self):
        got = _suggest(DomainMail("mx", ("mailserver.purelymail.com",)), provider="purelymail")
        assert (got["state"], got["address"]) == ("offer", "istota@istota.example.com")

    def test_an_mx_at_another_provider_offers_nothing(self):
        got = _suggest(DomainMail("mx", ("aspmx1.migadu.com",)), provider="purelymail")
        assert (got["state"], got["address"], got["mx"]) == ("elsewhere", "", ["aspmx1.migadu.com"])

    @pytest.mark.parametrize("provider", ["", "self_hosted", "one_from_a_later_release"])
    def test_an_mx_nobody_here_can_judge_is_shown_and_asked_about(self, provider):
        got = _suggest(DomainMail("mx", ("mx.example.net",)), provider=provider)
        assert (got["state"], got["address"], got["mx"]) == (
            "ask", "istota@istota.example.com", ["mx.example.net"],
        )

    @pytest.mark.parametrize("name", [
        "", "localhost:8181", "127.0.0.1", "192.0.2.7", "istota", "istota.local", "istota.lan",
    ])
    def test_no_public_name_offers_nothing(self, name):
        assert _suggest(_refuse, name=name)["state"] == "none"

    def test_a_null_mx_takes_no_mail(self):
        got = _suggest(DomainMail("no_mail"), provider="purelymail")
        assert (got["state"], got["address"], got["reason"]) == (
            "offer", "istota@istota.example.com", "no_mail",
        )

    def test_a_failed_lookup_offers_nothing_and_says_so(self):
        got = _suggest(DomainMail("failed"))
        assert (got["state"], got["address"], got["domain"]) == ("failed", "", "istota.example.com")

    def test_an_install_with_an_address_is_offered_nothing(self):
        assert _suggest(_refuse, bot_email="istota@bot.example.com")["state"] == "none"
        assert _suggest(_refuse, bot_email="istota@bot.example.com", tunnel="cloudflare")["state"] == "none"

    def test_a_personal_gmail_account_has_no_domain_to_offer(self):
        assert _suggest(_refuse, provider="gmail")["state"] == "none"

    @pytest.mark.parametrize("bot_name, local", [
        ("Istota", "istota"), ("Ada  Lovelace!", "ada-lovelace"), ("Żółw", "zow"),
        ("机器人", "istota"), ("", "istota"), ("Postmaster", "istota"), ("a@b\n", "a-b"),
    ])
    def test_the_bots_name_as_a_local_part(self, bot_name, local):
        assert bot_local_part(bot_name) == local


class TestAddressCheck:
    @pytest.mark.parametrize("found, provider, state", [
        (DomainMail("mx", ("eu1-smtp.messagingengine.com",)), "fastmail", "ok"),
        (DomainMail("mx", ("aspmx.l.google.com",)), "google_workspace", "ok"),
        (DomainMail("mx", ("mx.example.net",)), "fastmail", "elsewhere"),
        (DomainMail("mx", ("mx.example.net",)), "", "mx"),
        (DomainMail("none"), "fastmail", "none"),
        (DomainMail("no_mail"), "", "no_mail"),
        (DomainMail("none", cname=True), "", "cname"),
        (DomainMail("failed"), "", "failed"),
    ])
    def test_what_a_typed_domain_says(self, found, provider, state):
        got = check_address_domain("istota@bot.example.com", provider, lookup=lambda _name: found)
        assert (got["state"], got["domain"]) == (state, "bot.example.com")

    @pytest.mark.parametrize("address", ["", "istota", "@bot.example.com", "istota@localhost", "istota@"])
    def test_no_domain_is_no_lookup(self, address):
        assert check_address_domain(address, "", lookup=_refuse)["state"] == ""

    def test_a_personal_gmail_address_is_not_looked_up(self):
        assert check_address_domain("bot@gmail.com", "gmail", lookup=_refuse)["state"] == ""

    def test_one_name_is_looked_up_once(self):
        asked = []

        def lookup(name):
            asked.append(name)
            return DomainMail("none")

        got = describe(
            address="istota@istota.example.com", bot_email="", bot_name="Istota",
            site_name="istota.example.com", tunnel="", provider_id="", lookup=lookup,
        )
        assert asked == ["istota.example.com"]
        assert (got["suggestion"]["state"], got["domain"]["state"]) == ("offer", "none")


class TestLookup:
    def test_mx_hosts_come_back_in_order(self, monkeypatch):
        asked = _resolver(monkeypatch, {"MX": [_Record(20, "B.example.net."), _Record(10, "a.example.net.")]})
        assert lookup_domain_mail("istota.example.com") == DomainMail("mx", ("a.example.net", "b.example.net"))
        # The name as it stands, with no search domain of the host's added.
        assert asked == [("istota.example.com.", "CNAME"), ("istota.example.com.", "MX")]

    def test_a_null_mx(self, monkeypatch):
        _resolver(monkeypatch, {"MX": [_Record(0, ".")]})
        assert lookup_domain_mail("example.com") == DomainMail("no_mail")

    def test_a_cname(self, monkeypatch):
        _resolver(monkeypatch, {"CNAME": [_Record()], "MX": [_Record(10, "mx.example.net.")]})
        assert lookup_domain_mail("example.com") == DomainMail("mx", ("mx.example.net",), cname=True)

    @pytest.mark.parametrize("error", [dns.resolver.NoAnswer, dns.resolver.NXDOMAIN])
    def test_no_record_and_no_name_are_no_mx(self, monkeypatch, error):
        _resolver(monkeypatch, {"CNAME": error, "MX": error})
        assert lookup_domain_mail("example.com") == DomainMail("none")

    @pytest.mark.parametrize("rdtype", ["CNAME", "MX"])
    @pytest.mark.parametrize("error", [dns.exception.Timeout, dns.resolver.NoNameservers, OSError])
    def test_any_failure_is_not_no_mx(self, monkeypatch, rdtype, error):
        _resolver(monkeypatch, {rdtype: error})
        assert lookup_domain_mail("example.com").state == "failed"

    def test_a_host_with_no_resolver_settings(self, monkeypatch):
        def broken():
            raise dns.resolver.NoResolverConfiguration

        monkeypatch.setattr(dns.resolver, "Resolver", broken)
        assert lookup_domain_mail("example.com").state == "failed"

    def test_a_name_dns_cannot_hold(self, monkeypatch):
        _resolver(monkeypatch, {})
        assert lookup_domain_mail("a" * 64 + ".example.com").state == "failed"

    def test_a_lean_install_could_not_check(self, monkeypatch):
        real = builtins.__import__

        def without_dns(name, *args, **kwargs):
            if name.partition(".")[0] == "dns":
                raise ImportError(name)
            return real(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", without_dns)
        assert lookup_domain_mail("example.com").state == "failed"

    def test_the_two_questions_share_one_time_limit(self, monkeypatch):
        clock = iter([0.0, 0.0, domain_dns.LOOKUP_SECONDS + 1])
        monkeypatch.setattr(domain_dns, "time", type("T", (), {"monotonic": staticmethod(lambda: next(clock))}))
        asked = _resolver(monkeypatch, {})
        assert lookup_domain_mail("example.com").state == "failed"
        assert [rdtype for _name, rdtype in asked] == ["CNAME"]
