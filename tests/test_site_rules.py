"""The sites an admin allowed or blocked: which host a block covers, what an admin may
block, and the rules one task reads.

A host reaches the comparison as a browser, a proxy client or a resolver spelled it, and
each of them reads more than one spelling of a name or an address. A spelling that is
compared as something else is a way around the block, so the tables below are the rule.
"""

from __future__ import annotations

import sqlite3

import pytest

from istota import db
from istota.rooms import site_rules
from istota.rooms.network_requests import RequestRefused
from istota.rooms.site_rules import SiteRules

SITE = "example.com"
ADDRESS = "198.51.100.7"
V6 = "2001:db8::7"
#: `bücher.example` as it is looked up.
BUECHER = "xn--bcher-kva.example"


@pytest.fixture
def conn(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    with db.get_db(path) as c:
        yield c


def _rule(conn, host, rule="block", *, user="", note="", at="2027-01-01T00:00:00.000Z"):
    conn.execute(
        "INSERT INTO site_rules (host, user_id, rule, note, set_by, set_at) "
        "VALUES (?, ?, ?, ?, 'carol', ?)", (host, user, rule, note, at))


class TestBlocking:
    @pytest.mark.parametrize("host", [
        SITE, "api.example.com", "a.b.c.example.com", "_dmarc.example.com",
        "EXAMPLE.com", "Api.Example.COM", "example.com.", "api.example.com.", "example.com..",
        " example.com ", "example.com\n",
        # One layer of percent encoding, as a browser undoes it.
        "ex%61mple.com", "%65xample.com", "example%2Ecom", "a%2eexample.com", "example.com%20",
        "ex%EF%BD%81mple.com",
        # Letters and dots that a resolver or a browser folds into ASCII.
        "ｅxample.com", "example。com", "example．com", "example｡com", "api。example。com",
        "example\N{ONE DOT LEADER}com", "ℰxample.com", "ｅｘａｍｐｌｅ.com",
        # Characters that are dropped.
        "exam\N{SOFT HYPHEN}ple.com", "exam\N{ZERO WIDTH JOINER}ple.com", "exam\N{WORD JOINER}ple.com",
        "exam\N{VARIATION SELECTOR-16}ple.com",
        # The same ones from after Unicode 3.2, which Python's codec sends as another name
        # and a browser does not.
        "ex\N{SQUARED LATIN CAPITAL LETTER A}mple.com", "exam\N{INVISIBLE PLUS}ple.com", "exam\N{VARIATION SELECTOR-17}ple.com",
        "xn--exmple-qu04e.com", "xn--example-fl7c.com", "XN--EXAMPLE-FL7C.com",
        "a.xn--example-fl7c.com",
    ])
    def test_a_block_covers_the_name_and_what_is_below_it(self, host):
        assert site_rules.blocking({"other.example", SITE}, host) == SITE
        assert SiteRules(blocked=frozenset({SITE})).blocks(host)

    @pytest.mark.parametrize("host", [
        "notexample.com", "example.com.evil.example", "example.co", "example.comm", "com",
        "xexample.com", "api-example.com", "example", "example-com.example", "examp1e.com",
        "ехample.com",  # Cyrillic letters: another name
        "xn--xample-2of.com", "xn--zzzzzzzz99999.com", "xn--.com", "xn--example.com",
        ADDRESS, V6, f"[{V6}]", "localhost",
    ])
    def test_another_name_is_not_covered(self, host):
        assert site_rules.blocking({SITE}, host) is None
        assert not SiteRules(blocked=frozenset({SITE})).blocks(host)

    @pytest.mark.parametrize("host", [
        "bücher.example", "BÜCHER.example.", "bu\N{COMBINING DIAERESIS}cher.example", BUECHER,
        "XN--BCHER-KVA.example", "shop.bücher.example", "b%C3%BCcher.example",
    ])
    def test_a_name_in_another_alphabet_is_one_name(self, host):
        assert site_rules.blocking({BUECHER}, host) == BUECHER

    @pytest.mark.parametrize("entry", ["strasse.example", "xn--strae-oqa.example"])
    @pytest.mark.parametrize("host", [
        "straße.example", "STRAẞE.example", "strasse.example", "xn--strae-oqa.example",
        "a.xn--strae-oqa.example",
    ])
    def test_a_letter_two_standards_read_differently_is_both(self, entry, host):
        """Python looks up `strasse` for it and a browser `xn--strae-oqa`."""
        assert site_rules.blocking({entry}, host) == entry

    @pytest.mark.parametrize("host", [
        ADDRESS, f"{ADDRESS}.", f" {ADDRESS} ", f"[{ADDRESS}]", f"{ADDRESS}%20",
        "3325256711", "0xC6336407", "0xc6336407.", "198.3367943", "198.51.25607", "0306.063.0144.07",
        "0xc6.0x33.0x64.0x7", "0306.51.0x64.7", "198.51.100.007",
        "１９８.51.100.7", "①98.51.100.7", "198。51。100。7", "%31%39%38.51.100.7",
        f"::ffff:{ADDRESS}", f"[::ffff:{ADDRESS}]", "::FFFF:c633:6407", "0:0:0:0:0:ffff:c633:6407",
        f"%5B::ffff:{ADDRESS}%5D", f"[::ffff:{ADDRESS}%25eth0]",
    ])
    def test_an_address_is_what_its_spelling_means(self, host):
        assert site_rules.blocking({SITE, ADDRESS}, host) == ADDRESS

    @pytest.mark.parametrize("host", ["198.51.0x.1", "198.51.0X.0x1", "0xc6330001"])
    def test_an_empty_hex_number_is_zero_as_in_a_browser(self, host):
        assert site_rules.blocking({"198.51.0.1"}, host) == "198.51.0.1"

    @pytest.mark.parametrize("host", [
        V6, f"[{V6}]", "2001:DB8:0:0::7", "2001:0db8:0000:0000:0000:0000:0000:0007", f"{V6}%eth0",
        f"[{V6}%25eth0]",
    ])
    def test_an_ipv6_address_has_one_form(self, host):
        assert site_rules.blocking({V6}, host) == V6

    @pytest.mark.parametrize("host", [
        "198.51.100.8", "1.198.51.100.7", "a.198.51.100.7", "51.100.7", "3325256712",
        f"{ADDRESS}.example", V6, "2001:db8::8", SITE,
    ])
    def test_an_address_entry_covers_only_itself(self, host):
        assert site_rules.blocking({ADDRESS}, host) is None

    def test_a_name_entry_covers_no_address(self):
        assert site_rules.blocking({"100.7", "7"}, ADDRESS) is None

    def test_an_entry_written_by_hand_is_compared_by_what_it_means(self):
        assert site_rules.blocking({"API.Example.com."}, "a.api.example.com") == "API.Example.com."

    def test_the_widest_entry_is_named(self):
        """It is the one to remove first."""
        hosts = {"a.b.example.com", "b.example.com", SITE}
        assert site_rules.blocking(hosts, "x.a.b.example.com") == SITE

    def test_no_entries_cover_nothing(self):
        assert site_rules.blocking((), SITE) is None


class TestWhatCannotBeCompared:
    @pytest.mark.parametrize("host", [
        "", " ", ".", "exa mple.com", "exa\tmple.com", "exa\nmple.com", "example.com\x00", "example.com/x",
        "user@example.net", "example.net:443", ".example.net", "a..example.net", "*.example.net",
        "ex%2561mple.net", "ex%zzmple.net", "example.net%00", "example.net\\x", "[example.net:1]x",
        "::1::2", "ℂ℀.example", "אa.example", f"é{'a' * 70}.example",
    ])
    def test_it_is_not_opened_while_there_is_a_block(self, host):
        assert site_rules.blocking({SITE}, host) is None
        assert SiteRules(blocked=frozenset({SITE})).blocks(host)
        assert not SiteRules(allowed=frozenset({SITE})).blocks(host)

    def test_a_name_python_cannot_encode_again_is_still_a_name(self):
        """What a browser sends for a letter from after Unicode 3.2, or for a label that
        decodes to nothing that is a name."""
        rules = SiteRules(blocked=frozenset({SITE}))
        for host in ("xn--5t9h.example", "xn--0ca24w.example", "xn--a.example", "xn--99999999999.example"):
            assert not rules.blocks(host)

    def test_without_a_block_nothing_is_refused(self):
        rules = SiteRules(allowed=frozenset({SITE}))
        assert not rules.blocks(SITE)
        assert not SiteRules().blocks("")


class TestBlockTarget:
    @pytest.mark.parametrize("text,host", [
        (SITE, SITE), (" Example.COM. ", SITE), ("api.example.com", "api.example.com"),
        ("co.uk", "co.uk"), ("bücher.example", BUECHER), (BUECHER, BUECHER),
        (ADDRESS, ADDRESS), (V6, V6), (f"[{V6}]", V6), ("2001:DB8:0::7", V6),
        (f"::ffff:{ADDRESS}", ADDRESS), ("10.0.0.1", "10.0.0.1"),
        # No name a public registry sells, and hosts that are opened all the same.
        ("My_Bucket.example.net", "my_bucket.example.net"), ("_dmarc.example.com", "_dmarc.example.com"),
        ("a_.example.com", "a_.example.com"), ("-a.example.com", "-a.example.com"),
        ("a.0_1", "a.0_1"),
    ])
    def test_a_name_or_an_address_in_its_normal_form(self, text, host):
        assert site_rules.block_target(text) == host
        assert site_rules.blocking({host}, text) == host

    @pytest.mark.parametrize("text", [
        "", " ", "com", "localhost", "example.com:443", f"{ADDRESS}:80", f"[{V6}]:80",
        "https://example.com", "https://example.com/", "example.com/x", "*.example.com", "*",
        ".example.com", "a..example.com", "exa mple.com", "user@example.com", "ex%61mple.com",
        "skill:browse", "3325256711", "198.51.25607", "0x7f.0.0.1", "198.51.100.999", "fe80::1%eth0",
        f"{'a' * 64}.example", ".".join(["a" * 60] * 5), None, 7, ["example.com"],
        "my_bucket", "_", f"{'_' * 64}.example", ".".join(["a_" * 30] * 5), "a_b.7", "a_b.0x7f",
        "a_b.example.com:443", "https://a_b.example.com", "a_b.example.com/x", "*.a_b.example.com",
        "a_b..example.com", "a_b%2Eexample.com",
    ])
    def test_anything_else_is_refused_with_a_reason_for_the_form(self, text):
        with pytest.raises(RequestRefused) as refused:
            site_rules.block_target(text)
        assert refused.value.reason == "invalid_host"
        assert str(refused.value)


class TestRead:
    def test_a_task_reads_the_rules_for_everyone_and_its_users_own(self, conn):
        _rule(conn, SITE)
        _rule(conn, "one.example", user="alice")
        _rule(conn, "two.example", user="bob")
        _rule(conn, "open.example", "allow")

        rules = site_rules.read(conn, "alice")
        assert rules == SiteRules(
            blocked=frozenset({SITE, "one.example"}), allowed=frozenset({"open.example"}))
        assert site_rules.read(conn, "bob").blocked == {SITE, "two.example"}
        assert site_rules.read(conn, "").blocked == {SITE}

    def test_a_block_leaves_an_allow_for_the_same_name_standing(self, conn):
        _rule(conn, SITE, "allow")
        _rule(conn, SITE)
        rules = site_rules.read(conn, "alice")
        assert rules.allowed == {SITE} and rules.blocks(SITE)

    def test_an_allow_written_by_hand_opens_one_public_name_or_nothing(self, conn):
        for host in ("*.example.com", "example.com:8443", ADDRESS, "skill:browse", "com", "", SITE):
            _rule(conn, host, "allow")
        assert site_rules.read(conn, "alice").allowed == {SITE}

    def test_no_rules(self, conn):
        assert site_rules.read(conn, "alice") == SiteRules()

    def test_blocks_that_cannot_be_read_are_not_no_blocks(self, conn):
        conn.execute("DROP TABLE site_rules")
        with pytest.raises(sqlite3.OperationalError):
            site_rules.read(conn, "alice")


class TestTheTable:
    def test_the_newest_rule_lists_first(self, conn):
        _rule(conn, SITE, note="Slow", at="2027-01-01T00:00:00.000Z")
        _rule(conn, "b.example", "allow", at="2027-01-03T00:00:00.000Z")
        _rule(conn, "a.example", user="bob", at="2027-01-03T00:00:00.000Z")

        listed = site_rules.list_rules(conn)
        assert [row["host"] for row in listed] == ["a.example", "b.example", SITE]
        assert listed[-1] == {
            "host": SITE, "user_id": "", "rule": "block", "note": "Slow", "set_by": "carol",
            "set_at": "2027-01-01T00:00:00.000Z",
        }

    def test_one_users_allow_is_a_grant_and_not_a_rule(self, conn):
        with pytest.raises(sqlite3.IntegrityError):
            _rule(conn, SITE, "allow", user="alice")

    def test_a_rule_is_an_allow_or_a_block_and_there_is_one_of_each(self, conn):
        with pytest.raises(sqlite3.IntegrityError):
            _rule(conn, SITE, "ask")
        _rule(conn, SITE)
        with pytest.raises(sqlite3.IntegrityError):
            _rule(conn, SITE)
