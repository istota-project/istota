"""Which connections go through the VPN, and the CONNECT exchange that asks for one."""

import ast
import ipaddress
import sys
from pathlib import Path

import pytest

from istota.config import VPN_PARTS, VpnConfig
from istota.sandbox import vpn_route
from istota.sandbox.vpn_route import (
    VPN_PROXY,
    VpnRoute,
    connect_accepted,
    connect_request,
    vpn_addresses,
)

ROUTE = VpnRoute(("example.gov", "example.org", "192.0.2.7", "2.8"))


class TestApplies:
    @pytest.mark.parametrize("host", ["www.ex\xadample.gov", "www.ex\xaample.gov", "www.example\u3002gov"])
    def test_a_spelling_the_resolver_folds_into_a_listed_name(self, host):
        assert host.encode("idna") == b"www.example.gov"
        assert ROUTE.applies(host, True) is True

    def test_a_listed_punycode_name_written_out(self):
        assert VpnRoute(("xn--bcher-kva.example",)).applies("b\xfccher.example", True) is True

    def test_a_name_the_resolver_refuses_is_no_error(self):
        assert ROUTE.applies("\xfc" * 80 + ".example", True) is False

    @pytest.mark.parametrize("host", [
        "example.gov", "www.example.gov", "a.b.example.gov", "example.org", "192.0.2.7",
    ])
    def test_a_listed_host_and_its_subdomains(self, host):
        assert ROUTE.applies(host, True) is True

    @pytest.mark.parametrize("host", [
        "example.com", "notexample.gov", "example.gov.example.com", "gov", "192.0.2.70", "",
    ])
    def test_any_other_host_is_direct(self, host):
        assert ROUTE.applies(host, True) is False

    def test_an_address_matches_only_an_equal_entry(self):
        """"2.8" is an entry, and no address is a subdomain of it."""
        assert ROUTE.applies("192.0.2.8", True) is False

    @pytest.mark.parametrize("host", ["example.gov", "www.example.gov", "192.0.2.7"])
    def test_a_private_address_is_never_routed(self, host):
        assert ROUTE.applies(host, False) is False

    def test_no_hosts_routes_nothing(self):
        assert VpnRoute().applies("example.gov", True) is False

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
        assert VpnRoute(("*", "!bank.example", "!192.0.2.7")).applies(host, public) is through

    def test_a_direct_host_wins_over_a_listed_parent(self):
        route = VpnRoute(("example.gov", "!cdn.example.gov"))
        assert route.applies("www.example.gov", True) is True
        assert route.applies("a.cdn.example.gov", True) is False

    def test_the_proxy_is_the_vpn_container(self):
        assert ROUTE.proxy == VPN_PROXY == ("vpn", 8888)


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
        assert vpn.route("browser").applies("www.example.gov", True) is True

    @pytest.mark.parametrize("part", VPN_PARTS)
    @pytest.mark.parametrize("sites", [{"hosts": ["example.gov"]}, {"all_sites": True}], ids=["listed", "all"])
    def test_each_part_is_turned_on_and_off_by_itself(self, part, sites):
        others = [name for name in VPN_PARTS if name != part]
        only = VpnConfig(enabled=True, uses=[part], **sites)
        assert only.route(part).applies("www.example.gov", True) is True
        assert all(only.route(name) == VpnRoute() for name in others)
        without = VpnConfig(enabled=True, uses=others, **sites)
        assert without.route(part) == VpnRoute()
        assert all(without.route(name).applies("www.example.gov", True) for name in others)

    def test_every_part_uses_it_unless_told_otherwise(self):
        vpn = VpnConfig(enabled=True, all_sites=True)
        assert [vpn.route(part).hosts for part in VPN_PARTS] == [("*",)] * 3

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
        assert connect_request("192.0.2.9", 443) == (
            b"CONNECT 192.0.2.9:443 HTTP/1.1\r\nHost: 192.0.2.9:443\r\n\r\n"
        )

    @pytest.mark.parametrize("address", [
        "example.gov", "2001:db8::1", "192.0.2.9\r\nX: y", "", "192.0.2.9:80",
    ])
    def test_a_request_for_anything_but_an_ipv4_address_is_refused(self, address):
        with pytest.raises(ValueError):
            connect_request(address, 443)

    @pytest.mark.parametrize("head", [
        b"HTTP/1.1 200 OK\r\n\r\n",
        b"HTTP/1.0 200 Connection established\r\nVia: x\r\n\r\n",
        b"HTTP/1.1 200\r\n\r\n",
        b"HTTP/1.1 200 \r\n\r\n",
    ])
    def test_a_200_is_accepted(self, head):
        assert connect_accepted(head) is True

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
        assert connect_accepted(head) is False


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
