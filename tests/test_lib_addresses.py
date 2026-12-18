"""`lib.addresses.addresses_in_text`: the addresses a person wrote in free text.

It decides which recipient the user named for a fresh send (`own_send`), so a
miss holds a mail and a false find could clear one. These hold the shapes a
person types and the bound on time.
"""

import time

import pytest

from istota.lib.addresses import addresses_in_text


@pytest.mark.parametrize("text", [
    "Email vendor@supplier.example and ask if Thursday works.",
    "Email <vendor@supplier.example> and ask.",
    "Email Vendor Co <Vendor@Supplier.Example> please",
    "write to mailto:vendor@supplier.example today",
    "(vendor@supplier.example)",
    "Send it to vendor@supplier.example.",
    "Send it to vendor@supplier.example, then tell me.",
    "vendor@supplier.example",
])
def test_one_address_in_a_sentence(text):
    assert addresses_in_text(text) == ["vendor@supplier.example"]


def test_a_subdomain_and_plus_tag_are_kept():
    assert addresses_in_text("cc ana.b+orders@mail.shop.example!") == [
        "ana.b+orders@mail.shop.example",
    ]


def test_two_addresses_in_order_and_deduplicated():
    text = "send this to a@x.example and b@y.example, and again to A@X.example"
    assert addresses_in_text(text) == ["a@x.example", "b@y.example"]


@pytest.mark.parametrize("text", [
    "",
    "no address here",
    "meet @ noon",
    "user@localhost",
    "a@b.c",
    "twitter handle @vendor",
    "a@b.example1",
])
def test_nothing_that_is_not_an_address(text):
    assert addresses_in_text(text) == []


def test_an_over_long_local_part_is_not_cut_down_to_a_shorter_address():
    # The tail of a 70-character local part is a different mailbox.
    assert addresses_in_text("a" * 70 + "@x.example") == []


def test_a_letter_outside_ascii_does_not_shorten_the_address():
    assert addresses_in_text("josé@x.example") == []
    assert addresses_in_text("éa@x.example") == []


@pytest.mark.parametrize("text", [
    "@" * 200_000,
    "a" * 200_000 + "@",
    "a@" * 100_000,
    "a@" + "b." * 100_000,
    ("x" * 64 + "@" + "y" * 63 + ".") * 2_000,
])
def test_hostile_input_is_bounded_in_time(text):
    started = time.monotonic()
    addresses_in_text(text)
    assert time.monotonic() - started < 1.0


@pytest.mark.parametrize("text", [
    "write to bob@mail.example.рф today",
    "write to bob@corp.example.2nd today",
])
def test_a_domain_is_never_cut_short_at_a_dot(text):
    # The shorter domain is somebody else's mailbox.
    assert addresses_in_text(text) == []
