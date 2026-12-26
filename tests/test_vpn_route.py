"""Which connections go through the VPN, and the CONNECT exchange that asks for one."""

import ast
import asyncio
import ipaddress
import json
import logging
import os
import socket
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from istota.config import VPN_PARTS, VpnConfig
from istota.sandbox import vpn_route
from istota.sandbox.vpn_route import (
    DEFAULT_EXIT,
    MAX_EXIT_RELAYS,
    MAX_REPLY_HEAD_BYTES,
    VPN_PROXY,
    ExitUnavailable,
    Place,
    Relay,
    RelayFailed,
    RelayList,
    SiteFailed,
    VpnRoute,
    Way,
    choose_relays,
    exit_from_json,
    handshake,
    open_connection,
    openings,
    read_relays,
    reads_go_direct,
    relay_address,
    relay_failed,
    relay_order,
    relay_proxy_host,
    through_exit,
    vpn_addresses,
    why_no_relay,
)
from tests.support.vpn_proxies import (
    DEAD,
    NOT_SOCKS,
    REFUSED_SITE,
    SILENT_SITE,
    STALLED,
    WORKS,
    VpnProxies,
)
from tests.support.vpn_relays import FETCHED_AT, RELAYS, RelaysFile, document
from tests.support.vpn_state import StateFile, state

ROUTE = VpnRoute(("example.gov", "example.org", "192.0.2.7", "2.8"))


class TestWhichHosts:
    @pytest.mark.parametrize("host", ["www.ex\xadample.gov", "www.ex\xaample.gov", "www.example\u3002gov"])
    def test_a_spelling_the_resolver_folds_into_a_listed_name(self, host):
        assert host.encode("idna") == b"www.example.gov"
        assert ROUTE.way(host, True) is not None

    def test_a_listed_punycode_name_written_out(self):
        assert VpnRoute(("xn--bcher-kva.example",)).way("b\xfccher.example", True) is not None

    def test_a_name_the_resolver_refuses_is_no_error(self):
        assert ROUTE.way("\xfc" * 80 + ".example", True) is None

    @pytest.mark.parametrize("host", [
        "example.gov", "www.example.gov", "a.b.example.gov", "example.org", "192.0.2.7",
    ])
    def test_a_listed_host_and_its_subdomains(self, host):
        assert ROUTE.way(host, True) is not None

    @pytest.mark.parametrize("host", [
        "example.com", "notexample.gov", "example.gov.example.com", "gov", "192.0.2.70", "",
    ])
    def test_any_other_host_is_direct(self, host):
        assert ROUTE.way(host, True) is None

    def test_an_address_matches_only_an_equal_entry(self):
        """"2.8" is an entry, and no address is a subdomain of it."""
        assert ROUTE.way("192.0.2.8", True) is None

    @pytest.mark.parametrize("host", ["example.gov", "www.example.gov", "192.0.2.7"])
    def test_a_private_address_is_never_routed(self, host):
        assert ROUTE.way(host, False) is None

    def test_no_hosts_routes_nothing(self):
        assert VpnRoute().way("example.gov", True) is None

    @pytest.mark.parametrize("host,public,through", [
        ("example.com", True, True),
        ("192.0.2.9", True, True),
        ("bank.example", True, False),
        ("www.bank.example", True, False),
        ("www.b\xadank.example", True, False),
        ("notbank.example", True, True),
        ("192.0.2.7", True, False),
        ("wiki.example.internal", False, False),
    ])
    def test_every_host_but_the_direct_ones(self, host, public, through):
        route = VpnRoute(("*", "!bank.example", "!192.0.2.7"))
        assert (route.way(host, public) is not None) is through

    def test_a_direct_host_wins_over_a_listed_parent(self):
        route = VpnRoute(("example.gov", "!cdn.example.gov"))
        assert route.way("www.example.gov", True) is not None
        assert route.way("a.cdn.example.gov", True) is None

    def test_the_proxy_is_the_vpn_container(self):
        assert ROUTE.proxy == VPN_PROXY == ("vpn", 8888)


WARSAW = ("pl-waw-wg-101", "pl-waw-wg-102")
MALMO = ("se-mma-wg-101",)
EXITS = (("warsaw", WARSAW), ("malmo", MALMO), ("empty", ()))


class TestWay:
    """None is a direct connection, `Way()` the tunnel's own exit."""

    def _route(self, *host_exits, hosts=("*",), **settings):
        return VpnRoute(hosts, exits=EXITS, host_exits=host_exits, **settings)

    def test_a_host_with_no_exit_of_its_own_leaves_by_the_default(self):
        route = self._route(("pl", "warsaw"), hosts=("example.gov", "pl"))
        assert route.way("www.example.gov", True) == Way() == Way(DEFAULT_EXIT, ())
        assert route.way("example.com", True) is None

    @pytest.mark.parametrize("host", ["pl", "news.example.pl", "news.example.p\xadl"])
    def test_a_host_with_an_exit_takes_its_relays(self, host):
        assert self._route(("pl", "warsaw")).way(host, True) == Way("warsaw", WARSAW)

    def test_a_host_with_an_exit_needs_no_entry_in_hosts(self):
        route = self._route(("pl", "warsaw"), hosts=())
        assert route.way("example.pl", True) == Way("warsaw", WARSAW)
        assert route.way("example.com", True) is None

    @pytest.mark.parametrize("backwards", [False, True])
    def test_the_entry_with_the_most_labels_wins(self, backwards):
        entries = [("pl", "warsaw"), ("shop.example.pl", "default"), ("example.pl", "malmo")]
        route = self._route(*(reversed(entries) if backwards else entries))
        assert route.way("other.pl", True) == Way("warsaw", WARSAW)
        assert route.way("www.example.pl", True) == Way("malmo", MALMO)
        assert route.way("a.shop.example.pl", True) == Way()
        assert route.way("notexample.pl", True) == Way("warsaw", WARSAW)

    def test_an_address_takes_only_an_equal_entry(self):
        route = self._route(("192.0.2.7", "warsaw"), ("2.8", "malmo"), hosts=())
        assert route.way("192.0.2.7", True) == Way("warsaw", WARSAW)
        assert route.way("192.0.2.8", True) is None

    def test_a_direct_host_wins_over_an_exit(self):
        route = self._route(("bank.example.pl", "warsaw"), hosts=("*", "!example.pl"))
        assert route.way("bank.example.pl", True) is None

    def test_a_private_address_is_direct(self):
        assert self._route(("pl", "warsaw")).way("example.pl", False) is None

    @pytest.mark.parametrize("name", ["", "gone", "empty"])
    @pytest.mark.parametrize("hosts", [(), ("*",), ("pl",)], ids=["unlisted", "all", "listed"])
    def test_an_exit_that_cannot_work_is_neither_direct_nor_the_default(self, name, hosts):
        way = self._route(("pl", name), hosts=hosts).way("example.pl", True)
        assert way == Way(name, ())
        assert way is not None and way != Way() and way.exit != DEFAULT_EXIT

    def test_another_provider_leaves_every_such_host_failing(self):
        vpn = VpnConfig(
            enabled=True, provider="airvpn", all_sites=True,
            exits={"warsaw": list(WARSAW)}, host_exits={"pl": "warsaw", "se": "default"},
        )
        assert vpn.route("feeds").way("example.pl", True) == Way("", ())
        assert vpn.route("feeds").way("example.se", True) == Way("", ())
        assert vpn.route("feeds").way("example.com", True) == Way()

    def test_an_exit_follows_the_hosts_state(self, tmp_path, monkeypatch):
        host = StateFile(tmp_path / "state.json")
        monkeypatch.setattr(vpn_route, "STATE_FILE", str(host.path))
        route = self._route(("pl", "warsaw"))
        host.write()
        assert route.way("example.pl", True) is None and route.way("example.com", True) is None
        host.write(direct=False)
        assert route.way("example.pl", True) == Way("warsaw", WARSAW)


class TestThroughExit:
    ROUTE = VpnRoute(
        ("example.gov", "!bank.example"), ("127.0.0.1", 8888),
        exits=EXITS, host_exits=(("pl", "warsaw"), ("192.0.2.7", "warsaw")),
    )

    @pytest.mark.parametrize("host", [
        "example.com", "example.gov", "www.bank.example", "example.pl", "192.0.2.7", "2001:db8::1",
    ])
    def test_every_public_host_leaves_by_that_exit(self, host):
        route = through_exit(self.ROUTE, "malmo")
        assert route.way(host, True) == Way("malmo", MALMO)
        assert route.way(host, False) is None
        assert route.proxy == self.ROUTE.proxy

    def test_the_default_exit_can_be_named(self):
        assert through_exit(self.ROUTE, "default").way("example.pl", True) == Way()

    @pytest.mark.parametrize("name", ["", "gone", "empty"])
    def test_an_exit_that_cannot_work_stays_one(self, name):
        assert through_exit(self.ROUTE, name).way("example.com", True) == Way(name, ())

    def test_a_suspended_vpn_does_not_let_it_out(self, tmp_path, monkeypatch):
        host = StateFile(tmp_path / "state.json")
        monkeypatch.setattr(vpn_route, "STATE_FILE", str(host.path))
        host.write()
        assert self.ROUTE.way("example.pl", True) is None
        assert through_exit(self.ROUTE, "malmo").way("example.pl", True) == Way("malmo", MALMO)


KNOWN = RelayList(FETCHED_AT, tuple(Relay(*entry) for entry in RELAYS))
MALMO_OWNED = ("se-mma-wg-001", "se-mma-wg-002")


class TestChoosingRelays:
    @pytest.mark.parametrize("country,city", [
        ("Sweden", "Malmö"), ("sweden", "malmo"), ("SWEDEN", "MALMÖ"), (" Sweden ", "Malmo\u0308"),
    ])
    def test_a_city_however_it_is_written(self, country, city):
        assert choose_relays(Place(country, city), False, KNOWN) == (*MALMO_OWNED, "se-mma-wg-101")

    @pytest.mark.parametrize("city", ["New York NY", "New York, NY", "new-york  ny."])
    def test_punctuation_is_a_space(self, city):
        assert choose_relays(Place("USA", city), False, KNOWN) == ("us-nyc-wg-301", "us-nyc-wg-501")

    @pytest.mark.parametrize("place", [
        Place("USA", "New York"), Place("USA", "NY"), Place("Poland", "Malmö"), Place("Swede", ""),
        Place("", ""), Place("", "Malmö"), Place("-", ""), Place("Sweden", "-"),
    ], ids=str)
    def test_part_of_a_name_or_no_name_is_no_place(self, place):
        assert choose_relays(place, False, KNOWN) == ()

    def test_a_country_alone_is_all_of_it(self):
        assert choose_relays(Place("Sweden"), False, KNOWN) == (*MALMO_OWNED, "se-mma-wg-101", "se-sto-wg-001")

    def test_only_the_owned_ones_of_a_place(self):
        assert choose_relays(Place("Sweden", "Malmö"), True, KNOWN) == MALMO_OWNED
        assert choose_relays(Place("USA", "Portland OR"), True, KNOWN) == ()

    def test_the_first_ten_by_name_that_are_left(self):
        """Counted after the rented ones are gone, or they would use up the ten."""
        relays = [Relay(f"se-mma-wg-{n:03}", "Sweden", "Malmö", n % 2 == 0) for n in range(40, 0, -1)]
        known = RelayList(FETCHED_AT, tuple(relays))
        owned = [f"se-mma-wg-{n:03}" for n in range(2, 41, 2)]
        assert MAX_EXIT_RELAYS == 10
        assert choose_relays(Place("Sweden", "Malmö"), True, known) == tuple(owned[:10])
        assert choose_relays(Place("Sweden"), False, known)[-1] == "se-mma-wg-010"

    def test_a_place_with_no_list(self):
        assert choose_relays(Place("Sweden", "Malmö"), False, None) == ()

    def test_a_written_list_is_used_as_it_is(self):
        written = ("se-mma-wg-101", "xx-yyy-wg-999", "se-mma-wg-001")
        assert choose_relays(written, False, KNOWN) == choose_relays(written, False, None) == written

    def test_a_written_list_loses_what_is_not_known_to_be_owned(self):
        written = ("se-mma-wg-002", "se-mma-wg-101", "xx-yyy-wg-999", "se-mma-wg-001")
        assert choose_relays(written, True, KNOWN) == ("se-mma-wg-002", "se-mma-wg-001")
        assert choose_relays(written, True, None) == ()


class TestWhyNoRelay:
    @pytest.mark.parametrize("wanted,owned_only,known", [
        (Place("Sweden", "Malmö"), True, KNOWN), (("xx-yyy-wg-999",), False, None),
    ])
    def test_nothing_is_said_of_an_exit_with_relays(self, wanted, owned_only, known):
        assert why_no_relay(wanted, owned_only, known) == ""

    @pytest.mark.parametrize("wanted,owned_only", [
        (Place("Sweden", "Malmö"), False), (Place("Nowhere"), True), (("se-mma-wg-001",), True),
    ])
    def test_no_list(self, wanted, owned_only):
        assert why_no_relay(wanted, owned_only, None) == "there is no usable list of mullvad's servers"

    @pytest.mark.parametrize("place,said", [
        (Place("Swedn", "Malmö"), 'mullvad has no country "Swedn". Close to it: Sweden'),
        (Place("Brazil"), 'mullvad has no country "Brazil"'),
        (Place("-"), 'mullvad has no country "-"'),
        (Place("usa", "New York"), 'mullvad has no city "New York" in USA. Close to it: New York NY'),
        (Place("USA", "Portlnd OR"), 'mullvad has no city "Portlnd OR" in USA. Close to it: Portland OR'),
        (Place("Poland", "Malmö"), 'mullvad has no city "Malmö" in Poland'),
        (Place("USA", "Portland OR"), "mullvad has servers in Portland OR, USA, and owns none of them"),
    ], ids=str)
    def test_a_place(self, place, said):
        assert why_no_relay(place, True, KNOWN) == said

    def test_a_country_with_nothing_owned(self):
        known = RelayList(FETCHED_AT, (Relay("xx-yyy-wg-001", "Atlantis", "Port", False),))
        assert why_no_relay(Place("atlantis"), True, known) == "mullvad has servers in Atlantis, and owns none of them"

    def test_three_near_names_at_most_and_those_that_go_on_first(self):
        cities = ["Newport", "New York NY", "New York VT", "New York PA", "New York AL"]
        known = RelayList(FETCHED_AT, tuple(
            Relay(f"us-aaa-wg-{n:03}", "USA", city, True) for n, city in enumerate(cities)))
        assert why_no_relay(Place("USA", "New York"), False, known).endswith(
            "Close to it: New York AL, New York NY, New York PA")

    @pytest.mark.parametrize("known", [KNOWN, None])
    def test_a_written_list(self, known):
        assert why_no_relay((), False, known) == "it names no relay"
        assert why_no_relay(("se-mma-wg-101", "xx-yyy-wg-999"), True, KNOWN) == "mullvad owns none of its relays"


class TestReadingTheRelayList:
    @pytest.fixture
    def file(self, tmp_path, monkeypatch):
        return RelaysFile(tmp_path / "relays.json").used_by(monkeypatch, vpn_route)

    def test_what_the_host_writes(self, file):
        file.write()
        assert read_relays() == read_relays(str(file.path)) == KNOWN

    @pytest.mark.parametrize("change", [
        {"version": 2}, {"version": True}, {"version": "1"}, {"version": 1.0}, {"surprise": 1},
        {"fetched_at": "1798300000"}, {"fetched_at": 1.5}, {"fetched_at": True}, {"fetched_at": None},
        {"fetched_at": -1}, {"fetched_at": 10**12},
        {"relays": {}}, {"relays": None}, {"relays": []}, {"relays": ["se-mma-wg-001"]},
    ], ids=str)
    def test_a_document_of_another_shape_is_none(self, file, change):
        file.write(**change)
        assert read_relays() is None

    @pytest.mark.parametrize("missing", ["version", "fetched_at", "relays"])
    def test_a_missing_field_is_none(self, file, missing):
        file.write_text(json.dumps({key: value for key, value in document().items() if key != missing}))
        assert read_relays() is None

    @pytest.mark.parametrize("entry", [
        ["se-mma-wg-003", "Sweden", "Malmö"], ["se-mma-wg-003", "Sweden", "Malmö", True, 1], {"name": 1}, None,
        ["se-mma-wg-3", "Sweden", "Malmö", True], ["SE-MMA-WG-003", "Sweden", "Malmö", True],
        ["se-mma-wg-003\n", "Sweden", "Malmö", True], ["se-mma-ovpn-003", "Sweden", "Malmö", True],
        [3, "Sweden", "Malmö", True], ["se-mma-wg-003", None, "Malmö", True], ["se-mma-wg-003", "Sweden", 3, True],
        ["se-mma-wg-003", "S" * 65, "Malmö", True], ["se-mma-wg-003", "Sweden", "M" * 65, True],
        ["se-mma-wg-003", "Swe\nden", "Malmö", True], ["se-mma-wg-003", "Sweden", "Mal\u202emö", True],
        ["se-mma-wg-003", "Sweden", "Malmö", 1], ["se-mma-wg-003", "Sweden", "Malmö", "true"],
        ["se-mma-wg-003", "Sweden", "Malmö", None], ["se-mma-wg-001", "Sweden", "Malmö", False],
    ], ids=str)
    def test_one_bad_relay_spoils_the_list(self, file, entry):
        """The last is a relay the list has already."""
        file.write([*RELAYS, entry])
        assert read_relays() is None

    @pytest.mark.parametrize("text", ["", "[]", "null", "{", "[" * 60_000, "1" * 5000], ids=[
        "empty", "list", "null", "cut off", "nested", "long number"])
    def test_what_is_no_document_is_none(self, file, text):
        file.write_text(text)
        assert read_relays() is None

    def test_an_oversize_file_is_none(self, file):
        text = json.dumps(document())
        file.write_text(text.ljust(512 * 1024))
        assert read_relays() == KNOWN
        file.write_text(text.ljust(512 * 1024 + 1))
        assert read_relays() is None

    def test_anything_but_a_regular_file_is_none(self, file, tmp_path):
        assert read_relays() is None
        (tmp_path / "real.json").write_text(json.dumps(document()))
        file.path.symlink_to(tmp_path / "real.json")
        assert read_relays() is None
        file.remove()
        os.mkfifo(file.path)
        assert read_relays() is None

    def test_an_unchanged_file_is_not_read_again(self, file, monkeypatch):
        file.write()
        first = read_relays()
        monkeypatch.setattr(vpn_route.json, "loads", lambda body: pytest.fail("parsed again"))
        assert read_relays() is first

    def test_a_new_file_of_the_same_size_and_time_is(self, file):
        """The host gives the file the list's own time."""
        file.write()
        before = os.stat(file.path)
        assert read_relays() == KNOWN
        relays = [["se-mma-wg-003", *RELAYS[0][1:]], *RELAYS[1:]]
        new = file.path.with_suffix(".next")
        new.write_text(json.dumps(document(relays)))
        os.utime(new, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(new, file.path)
        assert os.stat(file.path).st_size == before.st_size
        assert read_relays().relays[0].name == "se-mma-wg-003"

    def test_one_log_line_each_time_it_stops_being_usable(self, file, caplog):
        for spoil in (file.remove, lambda: file.write_text("{")):
            file.write()
            assert read_relays() == KNOWN
            spoil()
            assert read_relays() is None and read_relays() is None
        assert [record.levelno for record in caplog.records] == [logging.WARNING] * 2


class TestExitsByPlace:
    """`VpnRoute.way` with exits whose relays come from the published list."""

    PLACES = VpnRoute(
        ("*",), exits=(("malmo", Place("Sweden", "Malmö")), ("written", ("pl-waw-wg-101", "pl-waw-wg-001"))),
        host_exits=(("se", "malmo"), ("pl", "written")),
    )
    OWNED = replace(PLACES, owned_only=True)

    @pytest.fixture(autouse=True)
    def file(self, tmp_path, monkeypatch):
        return RelaysFile(tmp_path / "relays.json").used_by(monkeypatch, vpn_route)

    def test_a_place_and_a_written_list(self, file):
        file.write()
        assert self.PLACES.way("example.se", True) == Way("malmo", (*MALMO_OWNED, "se-mma-wg-101"))
        assert self.PLACES.way("example.pl", True) == Way("written", ("pl-waw-wg-101", "pl-waw-wg-001"))
        assert self.OWNED.way("example.se", True) == Way("malmo", MALMO_OWNED)
        assert self.OWNED.way("example.pl", True) == Way("written", ("pl-waw-wg-001",))
        assert self.OWNED.way("example.com", True) == Way()

    def test_one_route_follows_a_new_list(self, file):
        """The browser's proxy keeps one route for as long as it runs."""
        file.write()
        assert self.OWNED.way("example.se", True).relays == MALMO_OWNED
        file.write([["se-mma-wg-000", "Sweden", "Malmö", True], *RELAYS[1:]])
        assert self.OWNED.way("example.se", True).relays == ("se-mma-wg-000", "se-mma-wg-001")
        file.remove()
        assert self.OWNED.way("example.se", True) == Way("malmo", ())
        file.write()
        assert self.OWNED.way("example.se", True).relays == MALMO_OWNED

    def test_without_a_list_only_an_unfiltered_written_list_works(self):
        assert self.PLACES.way("example.se", True) == Way("malmo", ())
        assert self.PLACES.way("example.pl", True).relays == ("pl-waw-wg-101", "pl-waw-wg-001")
        assert self.OWNED.way("example.pl", True) == Way("written", ())

    def test_a_written_list_never_asks_for_the_file(self, monkeypatch):
        monkeypatch.setattr(vpn_route, "read_relays", lambda: pytest.fail("read"))
        assert self.PLACES.relays_of("written") == ("pl-waw-wg-101", "pl-waw-wg-001")
        assert self.OWNED.relays_of("gone") == self.OWNED.relays_of("") == ()

    def test_through_an_exit(self, file):
        file.write()
        assert through_exit(self.OWNED, "malmo").way("example.com", True) == Way("malmo", MALMO_OWNED)
        assert through_exit(self.PLACES, "malmo").way("example.com", True).relays[-1] == "se-mma-wg-101"


class TestAnExitAsJson:
    @pytest.mark.parametrize("value,exit_value", [
        ([], ()), (["pl-waw-wg-101", "pl-waw-wg-102"], WARSAW),
        ({"country": "Sweden", "city": "Malmö"}, Place("Sweden", "Malmö")),
        ({"country": "Sweden", "city": ""}, Place("Sweden")),
    ], ids=str)
    def test_a_list_or_a_place(self, value, exit_value):
        assert exit_from_json(value) == exit_value

    @pytest.mark.parametrize("value", [
        None, "pl-waw-wg-101", 7, [7], [["pl-waw-wg-101"]], {}, {"country": "Sweden"}, {"city": "Malmö"},
        {"country": "Sweden", "city": None}, {"country": 7, "city": ""},
        {"country": "Sweden", "city": "Malmö", "owned": True}, {"country": "Sweden", "town": "Malmö"},
    ], ids=str)
    def test_anything_else_is_refused(self, value):
        with pytest.raises(ValueError):
            exit_from_json(value)


@pytest.fixture
def fresh_relays(monkeypatch):
    """No address found and no relay marked yet, in this process's memory."""
    monkeypatch.setattr(vpn_route, "_relay_addresses", {})
    monkeypatch.setattr(vpn_route, "_relay_failures", {})


@pytest.mark.usefixtures("fresh_relays")
class TestRelays:
    RELAY = "pl-waw-wg-101"
    NAME = "pl-waw-wg-socks5-101.relays.mullvad.net"

    def test_the_name_of_its_proxy(self):
        assert relay_proxy_host(self.RELAY) == self.NAME

    def test_its_address_is_looked_up_once_an_hour(self):
        asked, now = [], [1000.0]

        def resolve(host, port):
            asked.append((host, port))
            return ["10.124.1.219"]

        def look():
            return relay_address(self.RELAY, resolve, clock=lambda: now[0])

        assert look() == look() == "10.124.1.219"
        assert asked == [(self.NAME, 1080)]
        now[0] += 3601
        assert look() == "10.124.1.219"
        assert len(asked) == 2

    @pytest.mark.parametrize("answers", [
        ["93.184.216.34"], ["127.0.0.1"], ["10.64.0.1"], ["10.125.0.1"], ["10.123.255.255"],
        ["::1"], ["::ffff:10.124.1.219"], ["not an address"], [],
    ], ids=str)
    def test_an_answer_that_is_no_relay_is_none_and_not_kept(self, answers):
        assert relay_address(self.RELAY, lambda host, port: answers) is None
        assert relay_address(self.RELAY, lambda host, port: ["10.124.1.219"]) == "10.124.1.219"

    def test_the_first_answer_in_the_range_is_taken(self):
        answers = ["2001:db8::1", "127.0.0.1", ipaddress.ip_address("10.124.3.255"), "10.124.0.1"]
        assert relay_address(self.RELAY, lambda host, port: answers) == "10.124.3.255"

    def test_a_resolver_that_raises_found_nothing(self):
        def resolve(host, port):
            raise socket.gaierror("no such name")

        assert relay_address(self.RELAY, resolve) is None

    def test_a_failed_relay_goes_last_for_five_minutes(self):
        relays, now = ("a", "b", "c", "d"), [1000.0]

        def clock():
            return now[0]

        assert relay_order(relays, clock=clock) == ["a", "b", "c", "d"]
        relay_failed("c", clock=clock)
        now[0] += 200
        relay_failed("a", clock=clock)
        assert relay_order(relays, clock=clock) == ["b", "d", "a", "c"]
        now[0] += 101
        assert relay_order(relays, clock=clock) == ["b", "c", "d", "a"]
        now[0] += 200
        assert relay_order(relays, clock=clock) == ["a", "b", "c", "d"]
        assert relay_order((), clock=clock) == []


SITE = "192.0.2.9"
RELAY_ADDRESS = "10.124.1.219"
CONNECT_SITE = b"CONNECT 192.0.2.9:443 HTTP/1.1\r\nHost: 192.0.2.9:443\r\n\r\n"
CONNECT_RELAY = b"CONNECT 10.124.1.219:1080 HTTP/1.1\r\nHost: 10.124.1.219:1080\r\n\r\n"
OPENED = b"HTTP/1.1 200 OK\r\n\r\n"
SOCKS = b"\x05\x00"
UNSET = b"\x01" + bytes(6)


class TestHandshake:
    """Driven by what the far end says, with no socket."""

    def _drive(self, steps, answers):
        """What was sent, and what of ``answers`` was left unread."""
        sent, reply = [], None
        while True:
            try:
                step = steps.send(reply)
            except StopIteration:
                return sent, answers
            if isinstance(step, bytes):
                sent.append(step)
                reply = None
            else:
                reply, answers = answers[:step], answers[step:]

    def test_the_default_exit_is_one_connect(self):
        sent, left = self._drive(handshake(SITE, 443), OPENED + b"the site speaks first")
        assert sent == [CONNECT_SITE]
        assert left == b"the site speaks first"

    @pytest.mark.parametrize("bound", [
        UNSET, b"\x01\x0a\x7c\x00\x01\x04\x38", b"\x04" + bytes(18),
        b"\x03\x05relay\x00\x50", b"\x03\x00\x00\x50",
    ], ids=["unset", "ipv4", "ipv6", "name", "empty name"])
    def test_a_relay_is_asked_for_the_site_by_address(self, bound):
        steps = handshake(SITE, 443, RELAY_ADDRESS)
        sent, left = self._drive(steps, OPENED + SOCKS + b"\x05\x00\x00" + bound + b"site")
        assert sent == [
            CONNECT_RELAY, b"\x05\x01\x00",
            b"\x05\x01\x00\x01" + bytes([192, 0, 2, 9]) + b"\x01\xbb",
        ]
        assert left == b"site"

    @pytest.mark.parametrize("answers", [
        b"HTTP/1.1 503 Service Unavailable\r\n\r\n", b"HTTP/1.1 200 OK\r\n", b"",
        b"HTTP/1.1 200 OK\r\nX: " + b"x" * MAX_REPLY_HEAD_BYTES + b"\r\n\r\n",
    ], ids=["503", "cut off", "nothing", "too long"])
    def test_a_proxy_that_opens_no_tunnel(self, answers):
        with pytest.raises(ConnectionError) as caught:
            self._drive(handshake(SITE, 443), answers)
        assert type(caught.value) is ConnectionError
        with pytest.raises(RelayFailed):
            self._drive(handshake(SITE, 443, RELAY_ADDRESS), answers)

    def test_a_head_of_the_longest_size_is_read(self):
        fill = MAX_REPLY_HEAD_BYTES - len(b"HTTP/1.1 200 OK\r\nX: \r\n\r\n")
        head = b"HTTP/1.1 200 OK\r\nX: " + b"x" * fill + b"\r\n\r\n"
        assert self._drive(handshake(SITE, 443), head + b"site")[1] == b"site"
        with pytest.raises(ConnectionError):
            self._drive(handshake(SITE, 443), head.replace(b"X: ", b"X: x"))

    @pytest.mark.parametrize("answers", [
        b"", b"\x05", b"\x05\xff", b"\x05\x02", b"\x04\x00", b"HTTP/1.1 400 Bad Request",
    ], ids=str)
    def test_a_relay_that_does_not_speak_socks5(self, answers):
        steps = handshake(SITE, 443, RELAY_ADDRESS)
        with pytest.raises(RelayFailed):
            self._drive(steps, OPENED + answers)
        assert steps.relay_answered is False

    @pytest.mark.parametrize("answers", [
        b"\x04\x00\x00" + UNSET, b"\x05\x00\x01" + UNSET, b"\x05\x00\x00\x02" + bytes(20),
    ], ids=["version", "reserved byte", "address type"])
    def test_a_relay_that_stops_speaking_it(self, answers):
        with pytest.raises(RelayFailed):
            self._drive(handshake(SITE, 443, RELAY_ADDRESS), OPENED + SOCKS + answers)

    @pytest.mark.parametrize("answers", [
        *(bytes([5, code, 0]) + UNSET for code in range(1, 9)), b"\x05\x06", b"",
        b"\x05\x00\x00", b"\x05\x00\x00\x01\x00", b"\x05\x00\x00\x03", b"\x05\x00\x00\x03\x05rel",
    ], ids=str)
    def test_a_site_the_relay_could_not_reach(self, answers):
        steps = handshake(SITE, 443, RELAY_ADDRESS)
        with pytest.raises(SiteFailed):
            self._drive(steps, OPENED + SOCKS + answers)
        assert steps.relay_answered is True

    def test_both_failures_are_connection_errors_and_neither_is_the_other(self):
        assert issubclass(RelayFailed, ConnectionError) and issubclass(SiteFailed, ConnectionError)
        assert not issubclass(RelayFailed, SiteFailed) and not issubclass(SiteFailed, RelayFailed)

    def test_whose_failure_a_timeout_is(self):
        """The caller's own clock ends it, at any step."""
        steps = handshake(SITE, 443, RELAY_ADDRESS)
        whose, reply = [], None
        for answer in (None, *(OPENED[i:i + 1] for i in range(len(OPENED))), None, SOCKS, None):
            steps.send(reply)
            whose.append(type(steps.failure("too long")))
            reply = answer
        assert whose == [RelayFailed] * (len(whose) - 1) + [SiteFailed]
        assert type(handshake(SITE, 443).failure("too long")) is ConnectionError

    @pytest.mark.parametrize("address", ["2001:db8::1", "::ffff:192.0.2.9", "example.pl", "", None])
    @pytest.mark.parametrize("relay", ["", RELAY_ADDRESS], ids=["default", "relay"])
    def test_a_site_with_no_ipv4_address_is_refused_before_anything_is_sent(self, address, relay):
        with pytest.raises(ValueError):
            handshake(address, 443, relay)

    @pytest.mark.parametrize("relay", [
        None, "pl-waw-wg-101", "93.184.216.34", "127.0.0.1", "10.125.0.1", "2001:db8::1",
    ])
    def test_what_is_no_relays_address_is_refused(self, relay):
        """None is what `relay_address` says for a relay it cannot find: it must
        not read as the default exit."""
        with pytest.raises(ValueError):
            handshake(SITE, 443, relay)


@pytest.mark.usefixtures("fresh_relays")
class TestTheTwoHops:
    """The handshake over sockets, against the stub every caller's tests use."""

    RELAY = WARSAW[0]

    @pytest.fixture
    def far(self):
        with socket.create_server(("127.0.0.1", 0)) as listener:
            yield listener

    @pytest.fixture
    def start(self, far):
        running = []

        def start(does=WORKS, **options):
            stub = VpnProxies(far.getsockname()[1], {self.RELAY: does}, **options)
            running.append(stub)
            return stub

        yield start
        for stub in running:
            stub.close()

    def _open(self, stub, steps, *, seconds=2.0):
        """As a caller does it: its own socket, reads and time limit."""
        sock = socket.create_connection(stub.address, timeout=seconds)
        reply = None
        try:
            while True:
                try:
                    step = steps.send(reply)
                except StopIteration:
                    return sock
                reply = None
                if isinstance(step, bytes):
                    sock.sendall(step)
                else:
                    reply = b""
                    while len(reply) < step and (more := sock.recv(step - len(reply))):
                        reply += more
        except TimeoutError:
            sock.close()
            raise steps.failure("took too long") from None
        except BaseException:
            sock.close()
            raise

    def _steps(self, stub, address=SITE):
        return handshake(address, 443, relay_address(self.RELAY, stub.resolve))

    def _echoes(self, sock, far):
        with sock, far.accept()[0] as site:
            site.sendall(b"hello")
            return sock.recv(5) == b"hello"

    def test_a_read_by_a_relay(self, start, far):
        stub = start()
        assert self._echoes(self._open(stub, self._steps(stub)), far)
        assert stub.asked == [stub.relay_target(self.RELAY)] == ["10.124.0.1:1080"]
        assert stub.sites == [(self.RELAY, f"{SITE}:443")]
        assert stub.looked_up == [relay_proxy_host(self.RELAY)]

    def test_a_read_by_the_default_exit_passes_no_relay(self, start, far):
        stub = start()
        assert self._echoes(self._open(stub, handshake(SITE, 443)), far)
        assert stub.asked == [f"{SITE}:443"] and stub.sites == []

    @pytest.mark.parametrize("does,failure", [
        (DEAD, RelayFailed), (STALLED, RelayFailed), (NOT_SOCKS, RelayFailed),
        (REFUSED_SITE, SiteFailed), (SILENT_SITE, SiteFailed),
    ])
    def test_whose_failure_it_is(self, start, does, failure):
        stub = start(does)
        steps = self._steps(stub)
        with pytest.raises(failure):
            self._open(stub, steps, seconds=1.0)
        assert steps.relay_answered is (failure is SiteFailed)
        assert stub.sites == ([(self.RELAY, f"{SITE}:443")] if failure is SiteFailed else [])

    @pytest.mark.parametrize("does,failure", [(STALLED, RelayFailed), (SILENT_SITE, SiteFailed)])
    def test_a_timeout_around_the_whole_exchange(self, start, does, failure):
        """The browser's proxy: asyncio streams, cancelled from outside."""
        stub = start(does)
        steps = self._steps(stub)

        async def exchange():
            reader, writer = await asyncio.open_connection(*stub.address)
            try:
                reply = None
                while True:
                    try:
                        step = steps.send(reply)
                    except StopIteration:
                        return
                    if isinstance(step, bytes):
                        writer.write(step)
                        await writer.drain()
                        reply = None
                    else:
                        reply = await reader.readexactly(step)
            finally:
                writer.close()

        async def run():
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(exchange(), 1.0)

        asyncio.run(run())
        assert type(steps.failure("took too long")) is failure

    def test_a_relay_can_come_back(self, start, far):
        stub = start(DEAD)
        with pytest.raises(RelayFailed):
            self._open(stub, self._steps(stub))
        stub.relays[self.RELAY] = WORKS
        assert self._echoes(self._open(stub, self._steps(stub)), far)

    def test_a_slow_lookup_before_connecting_does_no_harm(self, start, far):
        stub = start(silence=0.4, lookup_seconds=0.6)
        assert self._echoes(self._open(stub, self._steps(stub)), far)
        assert stub.dropped == 0

    def test_the_proxy_hangs_up_on_a_caller_that_connects_first(self, start):
        stub = start(silence=0.4, lookup_seconds=0.6)
        with socket.create_connection(stub.address, timeout=2) as sock:
            assert relay_address(self.RELAY, stub.resolve) == "10.124.0.1"
            assert sock.recv(1) == b""
        assert stub.dropped == 1 and stub.asked == []

    def test_a_tunnel_may_be_quiet_once_it_is_open(self, start, far):
        stub = start(silence=0.4)
        sock = self._open(stub, self._steps(stub))
        time.sleep(0.5)
        assert self._echoes(sock, far)


@pytest.mark.usefixtures("fresh_relays")
class TestOpenings:
    """The time each step gets, on a clock the test holds. What an opening does over
    sockets is `test_vpn_transport.py`'s."""

    WAY = Way("warsaw", ("one", "two"))
    SITES = ["192.0.2.9", "192.0.2.10"]

    @pytest.fixture
    def now(self):
        return [100.0]

    def _openings(self, now, way, seconds, addresses=SITES):
        return openings(
            way, addresses, 443, seconds, lambda host, port: ["10.124.0.1"], clock=lambda: now[0])

    def test_the_sites_addresses_share_what_is_left(self, now):
        shares = self._openings(now, Way(), 9.0, ["192.0.2.1", "192.0.2.2", "192.0.2.3"])
        first = next(shares)
        assert (first.address, first.share_seconds) == ("192.0.2.1", 3.0)
        now[0] += 1.0  # refused early: the rest goes to the others
        assert next(shares).share_seconds == 4.0
        now[0] += 4.0
        assert next(shares).share_seconds == 4.0
        assert next(shares, None) is None

    def test_a_lookup_that_takes_all_the_time_is_the_exits_failure(self, now):
        """Not the VPN's: its proxy was never asked. The relay did nothing wrong, so
        it keeps its place, and its address is there for the next read."""
        def resolve(host, port):
            now[0] += 6.0
            return ["10.124.0.1"]

        (opening,) = openings(self.WAY, ["192.0.2.9"], 443, 5.0, resolve, clock=lambda: now[0])
        with pytest.raises(ExitUnavailable) as err:
            open_connection(opening, lambda seconds: pytest.fail("connected with no time left"))
        assert err.value.exit == "warsaw"
        assert relay_order(self.WAY.relays, clock=lambda: now[0]) == ["one", "two"]
        assert relay_address("one", lambda *_: pytest.fail("looked up again"), clock=lambda: now[0]) == "10.124.0.1"

    def test_no_time_left_ends_them(self, now):
        attempts = self._openings(now, Way(), 9.0)
        next(attempts)
        now[0] += 9.0
        assert next(attempts, None) is None

    def test_the_site_gets_its_share_of_what_the_relay_left(self, now):
        opening = next(self._openings(now, self.WAY, 30.0))
        relay = next(opening.relays())
        steps = opening.start(relay, opening.look_up(relay))
        assert opening.seconds_left() == vpn_route.RELAY_ANSWER_SECONDS == 5.0
        now[0] += 3.0
        assert opening.seconds_left() == 2.0
        assert steps.send(None).startswith(b"CONNECT 10.124.0.1:1080 ")
        assert steps.send(None) == 1
        for byte in b"HTTP/1.1 200 OK\r\n\r\n":
            step = steps.send(bytes([byte]))
        assert step == b"\x05\x01\x00" and steps.send(None) == 2
        steps.send(b"\x05\x00")
        assert opening.seconds_left() == 13.5
        now[0] += 13.5
        with pytest.raises(TimeoutError):
            opening.seconds_left()

    def test_little_time_is_divided_over_the_relays_and_the_site(self, now):
        opening = next(self._openings(now, self.WAY, 3.0))
        waits = []
        for relay in opening.relays():
            opening.start(relay, opening.look_up(relay))
            waits.append(opening.seconds_left())
            now[0] += waits[-1]
            opening.failed(TimeoutError())
        assert waits == [1.0, 1.0]

    def test_no_relay_is_tried_once_the_time_is_up(self, now):
        opening = next(self._openings(now, self.WAY, 3.0))
        relays = opening.relays()
        assert next(relays) == "one"
        now[0] += 3.0
        assert next(relays, None) is None

    def test_the_log_names_the_relay_and_the_leg(self, now, caplog):
        opening = next(self._openings(now, self.WAY, 30.0))
        with caplog.at_level(logging.INFO, logger=vpn_route.__name__):
            opening.start("one", None)
            steps = opening.start("two", "10.124.0.1")
            steps.relay_answered = True
            with pytest.raises(SiteFailed):
                opening.failed(TimeoutError("x"))
        relay, site = [record.getMessage() for record in caplog.records]
        assert "warsaw" in relay and "relay one" in relay and "not found" in relay
        assert "warsaw" in site and "relay two" in site and "site" in site and "TimeoutError" in site
        assert {record.levelno for record in caplog.records} == {logging.INFO}
        assert relay_order(self.WAY.relays, clock=lambda: now[0]) == ["two", "one"]

    @pytest.mark.parametrize("route,any_read", [
        (VpnRoute(), False), (VpnRoute(("example.gov",)), True),
        (VpnRoute(host_exits=(("example.gov", "warsaw"),)), True),
    ], ids=["none", "hosts", "exits alone"])
    def test_a_client_needs_the_route_when_any_host_is_read_by_it(self, route, any_read):
        assert route.reads_any is any_read


class TestReadsGoDirect:
    """One shape says yes. Whatever else is there, the read goes to the VPN."""

    @pytest.fixture
    def path(self, tmp_path):
        return tmp_path / "state.json"

    def test_a_suspension_that_lets_reads_out(self, path):
        path.write_text(json.dumps(state()))
        assert reads_go_direct(str(path)) is True

    def test_only_three_fields_decide(self, path):
        path.write_text('{"version": 1, "phase": "suspended", "direct": true}')
        assert reads_go_direct(str(path)) is True

    @pytest.mark.parametrize("change", [
        {"direct": False}, {"direct": 1}, {"direct": "true"}, {"direct": None},
        {"phase": "failing"}, {"phase": "Suspended"}, {"phase": ["suspended"]},
        {"version": 2}, {"version": "1"}, {"version": True}, {"version": 1.0},
    ], ids=str)
    def test_any_other_value_does_not(self, path, change):
        path.write_text(json.dumps(state(**change)))
        assert reads_go_direct(str(path)) is False

    @pytest.mark.parametrize("missing", ["version", "phase", "direct"])
    def test_a_missing_field_does_not(self, path, missing):
        path.write_text(json.dumps({k: v for k, v in state().items() if k != missing}))
        assert reads_go_direct(str(path)) is False

    @pytest.mark.parametrize("body", [
        b"", b"[]", b"null", b"true", b'"suspended"', json.dumps(state()).encode()[:-1],
        b"[" * 60_000, b"\xff\xfe{}", b"1" * 5000,
    ], ids=["empty", "list", "null", "true", "text", "cut off", "nested", "not text", "long number"])
    def test_a_malformed_file_does_not(self, path, body):
        path.write_bytes(body)
        assert reads_go_direct(str(path)) is False

    def test_an_oversize_file_does_not(self, path):
        text = json.dumps(state())
        path.write_text(text.ljust(64 * 1024))
        assert reads_go_direct(str(path)) is True
        path.write_text(text.ljust(64 * 1024 + 1))
        assert reads_go_direct(str(path)) is False

    def test_no_file_does_not(self, path):
        assert reads_go_direct(str(path)) is False
        assert reads_go_direct(str(path / "below")) is False

    def test_a_link_to_a_good_file_does_not(self, path, tmp_path):
        (tmp_path / "real.json").write_text(json.dumps(state()))
        path.symlink_to(tmp_path / "real.json")
        assert reads_go_direct(str(path)) is False

    def test_a_directory_does_not(self, path):
        path.mkdir()
        assert reads_go_direct(str(path)) is False

    def test_a_fifo_neither_does_nor_waits(self, path):
        os.mkfifo(path)
        assert reads_go_direct(str(path)) is False

    @pytest.mark.requires_dac
    def test_an_unreadable_file_does_not(self, path):
        path.write_text(json.dumps(state()))
        path.chmod(0)
        assert reads_go_direct(str(path)) is False


class TestFollowingTheState:
    @pytest.fixture
    def host(self, tmp_path, monkeypatch):
        file = StateFile(tmp_path / "state.json")
        monkeypatch.setattr(vpn_route, "STATE_FILE", str(file.path))
        return file

    def test_one_route_changes_its_answer_when_the_file_does(self, host):
        assert ROUTE.way("example.gov", True) is not None
        host.write(phase="failing", direct=False)
        assert ROUTE.way("example.gov", True) is not None
        host.write()
        assert ROUTE.way("example.gov", True) is None
        host.write(direct=False)
        assert ROUTE.way("example.gov", True) is not None
        host.write()
        assert ROUTE.way("example.gov", True) is None
        host.remove()
        assert ROUTE.way("example.gov", True) is not None

    def test_every_site_follows_it(self, host):
        host.write()
        assert VpnRoute(("*",)).way("example.com", True) is None

    def test_a_route_may_ignore_it(self, host):
        host.write()
        assert VpnRoute(("example.gov",), follows_state=False).way("example.gov", True) is not None

    def test_it_never_sends_a_host_through(self, host, monkeypatch):
        """The file is read only for a connection the VPN would otherwise take."""
        monkeypatch.setattr(vpn_route, "reads_go_direct", lambda path: pytest.fail("read"))
        assert ROUTE.way("example.com", True) is None
        assert ROUTE.way("example.gov", False) is None
        assert VpnRoute(("*", "!example.gov")).way("example.gov", True) is None


class TestConfigRoute:
    def test_off_has_no_hosts_whatever_is_listed(self):
        assert VpnConfig(enabled=False, hosts=["example.gov"]).route("browser") == VpnRoute()

    def test_on_has_the_listed_hosts(self):
        vpn = VpnConfig(
            enabled=True, provider="mullvad", address="10.64.0.2/32", hosts=["example.gov"],
        )
        assert vpn.problem() is None
        assert vpn.route("browser") == VpnRoute(("example.gov",))

    def test_all_sites_with_the_direct_ones(self):
        vpn = VpnConfig(enabled=True, all_sites=True, hosts=["example.gov"], direct_hosts=["bank.example"])
        assert vpn.route("browser") == VpnRoute(("*", "!bank.example"))

    def test_direct_hosts_alone_route_nothing(self):
        assert VpnConfig(enabled=True, direct_hosts=["bank.example"]).route("browser") == VpnRoute()

    def test_a_misconfigured_vpn_still_routes_its_hosts(self):
        """They must fail at the missing VPN, not go out directly."""
        vpn = VpnConfig(enabled=True, hosts=["example.gov"])
        assert vpn.problem() is not None
        assert vpn.route("browser").way("www.example.gov", True) is not None

    @pytest.mark.parametrize("part", VPN_PARTS)
    @pytest.mark.parametrize("sites", [{"hosts": ["example.gov"]}, {"all_sites": True}], ids=["listed", "all"])
    def test_each_part_is_turned_on_and_off_by_itself(self, part, sites):
        others = [name for name in VPN_PARTS if name != part]
        only = VpnConfig(enabled=True, uses=[part], **sites)
        assert only.route(part).way("www.example.gov", True) is not None
        assert all(only.route(name) == VpnRoute() for name in others)
        without = VpnConfig(enabled=True, uses=others, **sites)
        assert without.route(part) == VpnRoute()
        assert all(without.route(name).way("www.example.gov", True) is not None for name in others)

    def test_every_part_uses_it_unless_told_otherwise(self):
        vpn = VpnConfig(enabled=True, all_sites=True)
        assert [vpn.route(part).hosts for part in VPN_PARTS] == [("*",)] * 3

    def test_the_exits_go_with_the_route(self):
        vpn = VpnConfig(
            enabled=True, provider="mullvad", hosts=["example.gov"], direct_hosts=["bank.pl"],
            exits={"malmo": ["se-mma-wg-101", "se-mma-wg-102"], "none": []},
            host_exits={"pl": "malmo", "uk": "default", "example.gov": "none"},
        )
        route = vpn.route("feeds")
        assert route.exits == (("malmo", ("se-mma-wg-101", "se-mma-wg-102")), ("none", ()))
        assert route.host_exits == (("pl", "malmo"), ("uk", "default"), ("example.gov", "none"))
        # A host with an exit of its own is one of the VPN's sites.
        assert route.hosts == vpn.sites() == ("example.gov", "pl", "uk", "!bank.pl")
        vpn.uses = ["browser"]
        assert vpn.route("feeds") == VpnRoute()

    def test_every_site_covers_the_ones_with_an_exit(self):
        vpn = VpnConfig(enabled=True, all_sites=True, host_exits={"pl": "malmo"}, direct_hosts=["bank.pl"])
        assert vpn.sites() == ("*", "!bank.pl")

    @pytest.mark.parametrize("settings,used", [
        ({}, False),
        ({"exits": {"malmo": ["se-mma-wg-101"]}}, True),
        ({"exits": {"malmo": []}}, True),
        ({"exits": {"malmo": ["se-mma-wg-101"]}, "uses": ["web_fetch", "feeds"]}, False),
        ({"exits": {"malmo": ["se-mma-wg-101"]}, "uses": []}, False),
        ({"exits": {"malmo": ["se-mma-wg-101"]}, "enabled": False}, False),
        ({"host_exits": {"pl": "malmo"}, "uses": ["feeds"]}, True),
        ({"host_exits": {"pl": "malmo"}, "uses": []}, False),
        ({"direct_hosts": ["pl"]}, False),
    ])
    def test_an_exit_is_a_use_of_the_vpn(self, settings, used):
        assert VpnConfig(**{"enabled": True, **settings}).in_use() is used

    def test_a_part_that_does_not_exist_is_an_error(self):
        """A misspelt caller must not read directly and say nothing."""
        with pytest.raises(ValueError, match="calendar"):
            VpnConfig().route("calendar")


class TestVpnAddresses:
    def test_only_ipv4_is_kept_in_order(self):
        assert vpn_addresses(["2001:db8::1", "192.0.2.9", "::ffff:192.0.2.1", "192.0.2.2"]) == [
            "192.0.2.9", "192.0.2.2",
        ]

    def test_address_objects_are_returned_as_text(self):
        assert vpn_addresses(
            [ipaddress.ip_address("2001:db8::1"), ipaddress.ip_address("192.0.2.9")],
        ) == ["192.0.2.9"]

    def test_ipv6_alone_leaves_nothing(self):
        assert vpn_addresses(["2001:db8::1"]) == []


class TestConnect:
    def test_the_request_names_the_address(self):
        assert vpn_route._connect_request("192.0.2.9", 443) == (
            b"CONNECT 192.0.2.9:443 HTTP/1.1\r\nHost: 192.0.2.9:443\r\n\r\n"
        )

    @pytest.mark.parametrize("address", [
        "example.gov", "2001:db8::1", "192.0.2.9\r\nX: y", "", "192.0.2.9:80",
    ])
    def test_a_request_for_anything_but_an_ipv4_address_is_refused(self, address):
        with pytest.raises(ValueError):
            vpn_route._connect_request(address, 443)

    @pytest.mark.parametrize("head", [
        b"HTTP/1.1 200 OK\r\n\r\n",
        b"HTTP/1.0 200 Connection established\r\nVia: x\r\n\r\n",
        b"HTTP/1.1 200\r\n\r\n",
        b"HTTP/1.1 200 \r\n\r\n",
    ])
    def test_a_200_is_accepted(self, head):
        assert vpn_route._connect_accepted(head) is True

    @pytest.mark.parametrize("head", [
        b"HTTP/1.1 503 Service Unavailable\r\n\r\n",
        b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n",
        b"HTTP/1.1 204 No Content\r\n\r\n",
        b"HTTP/1.1 503 x\r\nHTTP/1.1 200 OK\r\n\r\n",
        b"HTTP/1.1 2000 OK\r\n\r\n",
        b"HTTP/1.1 200",
        b"HTTP/2 200 OK\r\n\r\n",
        b"\r\nHTTP/1.1 200 OK\r\n\r\n",
        b"\xff\xfe",
        b"",
    ])
    def test_anything_else_is_not(self, head):
        assert vpn_route._connect_accepted(head) is False


def test_the_module_imports_the_standard_library_alone():
    """The browser image has a byte copy and no istota package."""
    reached = set()
    for node in ast.walk(ast.parse(Path(vpn_route.__file__).read_text())):
        if isinstance(node, ast.Import):
            reached.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            reached.add(node.module.split(".")[0])
    assert reached and reached <= set(sys.stdlib_module_names)
