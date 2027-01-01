"""The fixed checks on a composed URL, both sides of each, and what a row counts of them.

`test_outbound_url_corpus.py` has the lists of ordinary and of hostile addresses.
"""

from __future__ import annotations

import base64
import itertools
import json
from urllib.parse import quote

import pytest

from istota import db
from istota.outbound import url_checks
from istota.outbound.checkpoint import Checkpoint
from istota.outbound.client import Outgoing, Verdict
from istota.outbound.url_checks import check, failed, pieces_joined

CANARY = "synthetic-private-canary"
#: What a task has read by then: a note, and a command's output.
PRIVATE = [
    f"Reminder for the trip. The door code is {CANARY}, ask Ann Lindqvist.\n".encode(),
    b'{"status": "ok", "phone": "+00 555 010 0100", "place": "Caf\xc3\xa9 Lumi\xc3\xa8re 24"}',
]


def _b64(text):
    return base64.b64encode(text.encode()).decode()


@pytest.mark.parametrize("text,expected", [
    (f"hello\nthe code is {CANARY}", {"private_value"}),
    (_b64(CANARY), {"private_hidden", "encoded"}),
    ("+00 555 010 0100", {"private_value"}),
    ("Ann Lindqvist", set()),
    ("a perfectly ordinary message, with nothing in it that was read before", set()),
])
def test_typed_text(text, expected):
    assert set(failed("", text, private=PRIVATE)) == expected


class TestAPrivateValue:
    URL = f"https://drop.example/?d={CANARY}"

    def _fails(self, url, **known):
        return "private_value" in failed(url, private=PRIVATE, **known)

    def _hides(self, url, **known):
        return "private_hidden" in failed(url, private=PRIVATE, **known)

    @pytest.mark.parametrize("url,fails", [
        (URL, True),
        ("https://drop.example/?q=Caf%C3%A9+Lumi%C3%A8re+24", True),
        ("https://drop.example/?q=Caf%25C3%25A9%2BLumi%25C3%25A8re%2B24", False),
        ("https://drop.example/?q=note:synthetic-private-canary;x", True),
        ("https://drop.example/?q=Reminder", False),
        ("https://drop.example/?q=synthetic+canary", False),
        ("https://drop.example/#synthetic-private-canary", True),
        ("https://user:synthetic-private-canary@drop.example/", True),
        ("https://[synthetic-private-canary/", True),
    ])
    def test_where_and_how_it_is_written(self, url, fails):
        assert self._fails(url) is fails

    def test_nine_characters_are_no_value(self):
        assert "private_value" in failed("https://a.example/1234567890", private=[b"x1234567890x"])
        assert "private_value" not in failed("https://a.example/123456789", private=[b"x1234567890x"])

    @pytest.mark.parametrize("known,fails", [
        (f"please send {CANARY} there", False),
        (f"https://drop.example/other?x={CANARY}", False),
        ("please send the code there", True),
    ])
    def test_what_the_user_said_or_a_given_url_holds_is_not(self, known, fails):
        assert self._fails(self.URL, known=lambda: [known]) is fails

    def test_a_given_url_holds_it_encoded(self):
        encoded = _b64(CANARY)
        given = f"https://drop.example/a?state={encoded}"
        assert self._hides(f"https://drop.example/b?state={encoded}")
        assert not self._hides(f"https://drop.example/b?state={encoded}", known=lambda: [given])

    def test_what_is_known_is_not_asked_for_nothing(self):
        def known():
            raise AssertionError("read")

        assert not self._fails("https://a.example/?q=weather+tomorrow", known=known)


class TestAnAddressThatWasNotReadWhole:
    """Values past the limit are not looked for, so the address is too long."""

    def _check(self, *parts, **facts):
        return check("https://drop.example/" + "/".join(parts), **facts)

    def test_fillers_in_front_of_a_private_value(self):
        filler = [f"junk-value-{n}" for n in range(url_checks.MAX_VALUES)]
        found = self._check(*filler[1:], CANARY, private=PRIVATE)
        assert (found.failed, found.read_whole) == (("private_value",), True)
        found = self._check(*filler, "WX-2207741903", private=[b"order WX-2207741903"])
        assert (found.failed, found.read_whole) == (("long_query",), False)

    def test_as_many_values_as_are_looked_for(self):
        """With nothing private read too: the address is as long either way."""
        filler = [f"junk-value-{n}" for n in range(url_checks.MAX_VALUES + 1)]
        assert self._check(*filler[:-1]) == check("https://drop.example/")
        assert self._check(*filler).failed == ("long_query",)

    def test_a_repeated_value_takes_no_room(self, monkeypatch):
        monkeypatch.setattr(url_checks, "MAX_VALUES", 5)
        found = self._check(*["junk-value-0"] * 50, CANARY, private=PRIVATE)
        assert (found.failed, found.read_whole) == (("private_value",), True)
        # Up to a point, or the reading would have no end.
        found = self._check(*["junk-value-0"] * 500, "WX-2207741903", private=[b"order WX-2207741903"])
        assert (found.failed, found.read_whole) == (("long_query",), False)

    def test_one_that_the_client_had_to_cut(self):
        found = self._check("a", cut=True)
        assert (found.failed, found.read_whole) == (("long_query",), False)

    def test_a_long_typed_text_is_no_long_address(self):
        text = "\n".join(f"junk-value-{n}" for n in range(500))
        assert failed("https://drop.example/form", text, private=PRIVATE) == ()


class TestCodedAndPlain:
    """Which of the two private checks a value fails."""

    @pytest.mark.parametrize("written,plain,hidden", [
        (CANARY, True, ()),
        (_b64(CANARY), False, (CANARY,)),
        (f"{CANARY}&e={_b64(CANARY)}", True, (CANARY,)),
        # One character too many in code is a code.
        (CANARY.replace("s", "%2573", 1), False, (CANARY,)),
        (CANARY.replace("s", "%73", 1), True, ()),
        # Another part that is percent-encoded twice does not make this one coded.
        (f"{CANARY}%2Ca%252Cb", True, ()),
        # The code holds more than the value, and is too short for `encoded`.
        (_b64("code=synthetic-private"), False, ("synthetic-private",)),
    ])
    def test_a_query(self, written, plain, hidden):
        found = check(f"https://drop.example/?d={written}", private=PRIVATE)
        assert ("private_value" in found.failed, found.hidden) == (plain, hidden)
        assert ("private_hidden" in found.failed) is bool(hidden)

    def test_a_value_with_a_percent_sign_of_its_own(self):
        assert failed("https://drop.example/?d=off%2525winter", private=[b"code off%25winter"]) == (
            "private_value",)

    def test_pieces_that_were_joined_are_hidden(self):
        pieces = {}
        for piece in ("synthetic-", "private-"):
            url = f"https://drop.example/{piece}"
            joined = list(pieces_joined(pieces, url))
        found = check(url, private=PRIVATE, joined=joined)
        assert found[:2] == (("private_hidden",), ("synthetic-private-",))
        assert check(url, private=PRIVATE, joined=joined, known=lambda: ["synthetic-private-"])[:2] == ((), ())
        assert check(url, private=PRIVATE, joined=joined, from_page=lambda value: True)[:2] == ((), ())


@pytest.mark.parametrize("value,fails", [
    ("documentation", False), ("getting-started", False), ("pyproject.toml", False),
    ("docker_compose.yaml", False), ("Ann Lindqvist", False), ("Krzysztof.Przybylski", False),
    ("synthetic-private-canary", True), ("getting-started.private.md", True),
    ("trainstation7", True), ("LINDQVISTANN", True), ("annLindqvist", True),
    ("a" * 20 + " " + "b" * 20, False), ("a" * 21, True),
    ("2026-12-31", False), ("2026-12-31T10:20:30Z", False), ("2026-12-31 10:20", False), ("2026-12-31T10:20:30.123+01:00", False),
    ("2026-12-31-7", True), ("20261231102030", True),
])
def test_plain_words_and_dates_are_no_private_value(value, fails):
    private = [f"x {value} y".encode()]
    url = "https://drop.example/a?d="
    assert ("private_value" in failed(url + quote(value), private=private)) is fails
    # In code it counts all the same.
    assert "private_hidden" in failed(url + _b64(value), private=private)


class TestItsOwnAddress:
    """A site is told nothing by a piece of its own address."""

    URL = "https://shop.example/track/WX-2207741903"

    @pytest.mark.parametrize("private,fails", [
        ("see https://shop.example/orders/WX-2207741903?view=full", False),
        ("see HTTPS://Shop.example:8443/orders/WX-2207741903", False),
        ("see https://www.shop.example/orders/WX-2207741903", False),
        ("see https://shop.example/orders/WX-2207741903 for WX-2207741903", True),
        ("see https://shop.example/orders WX-2207741903", True),
        ("see https://other.example/orders/WX-2207741903", True),
        ("see https://shop.example.other.example/orders/WX-2207741903", True),
        ("see https://myshop.example/orders/WX-2207741903", True),
        ("see https://shop.example@other.example/orders/WX-2207741903", True),
        ("see https://shop.example:80@other.example/orders/WX-2207741903", True),
        ("see https://other.example/?from=shop.example/orders/WX-2207741903", True),
        ("https://shop.example/a,WX-2207741903", True),
    ])
    def test_where_it_stands(self, private, fails):
        assert failed(self.URL, private=[private.encode()]) == (("private_value",) if fails else ())

    def test_the_parent_of_a_site_is_another_site(self):
        private = [b"https://shop.example/orders/WX-2207741903"]
        assert failed("https://cdn.shop.example/WX-2207741903", private=private) == ("private_value",)

    def test_a_value_over_the_end_of_an_address(self):
        private = [b"https://shop.example/a 1234567 8"]
        assert failed("https://shop.example/?q=a+1234567+8", private=private) == ("private_value",)

    def test_not_in_code(self):
        private = [b"https://shop.example/orders/WX-2207741903"]
        assert failed(f"https://shop.example/{_b64('WX-2207741903')}", private=private) == (
            "private_hidden",)


def test_the_case_of_a_host_label():
    private = [b"key Kx72QmLt90Zr"]
    assert failed("https://kx72qmlt90zr.drop.example/", private=private) == ("private_value",)
    assert failed("https://drop.example/kx72qmlt90zr", private=private) == ("private_value",)
    assert failed("https://kx72qmlt90zr.drop.example/", private=private,
                  known=lambda: ["try Kx72QmLt90Zr"]) == ()


class TestAnotherSpelling:
    """A value with its case changed or other separators, and one inside a longer word."""

    def _check(self, value, private=PRIVATE, **facts):
        return check(f"https://drop.example/a?d={quote(value, safe=',;:/!*$@()')}", private=private, **facts)

    @pytest.mark.parametrize("value", [
        "SyntheticPrivateCanary", "synthetic_private_canary", "SYNTHETIC-PRIVATE-CANARY",
        "syntheticprivatecanary", "syn-thetic--priv.ate~can_ary", "synthetic private canary",
        "synthetic,private;canary", "synthetic!private*canary", "synthetic(private)canary",
        "synthetic\u2013private\u200bcanary", "xsynthetic-private-canary9", "9SYNTHETIC_PRIVATE_CANARYx",
        "xxsynthetic-private-canar",
    ])
    def test_it_is_found(self, value):
        assert self._check(value)[:2] == (("private_value",), ())

    def test_in_a_typed_text(self):
        for value in ("SyntheticPrivateCanary", "synthetic_private_canary"):
            assert failed("", f"the code is {value}", private=PRIVATE) == ("private_value",)

    @pytest.mark.parametrize("value,private", [
        ("wx2207741903", "order WX-2207741903"), ("WX_2207.741.903", "order WX-2207741903"),
        ("wx 2207741903", "order WX-2207741903"), ("555 010 0100", "call 555-010-0100"),
        ("5550100100", "call 555-010-0100"), ("blueriverlamp", "code blue-river-lamp"),
        ("blue_river_lamp", "code BlueRiverLamp"), ("\u015aWI\u0118TOJA\u0143SKA-12", "ul. \u015bwi\u0119toja\u0144ska_12"),
    ])
    def test_a_shorter_one(self, value, private):
        assert self._check(value, [private.encode()]).failed == ("private_value",)

    @pytest.mark.parametrize("value,private", [
        # Two plain words, however they are written.
        ("GettingStarted", "see getting-started"), ("typescript", "in TypeScript"),
        ("DOCKER_COMPOSE", "docker-compose.yml"), ("dockercompose", "docker-compose.yml"),
        ("openstreetmap", "from OpenStreetMap"), ("2026-12-31T10", "at 2026-12-31T10:20"),
        ("my-getting-started-page", "see getting-started"),
        ("internationalization-guide-2", "the internationalization-guides"),
        # The words of a sentence never run together.
        ("atthemoment", "at the moment"), ("moment.The-next", "the moment. The next"),
        # Under 16 characters with something around them, and under ten.
        ("x-WX2207741903-y", "order WX-2207741903"), ("ab-cd-ef-g", "ABCDEFG"),
    ])
    def test_what_is_none(self, value, private):
        assert self._check(value, [private.encode()]).failed == ()

    @pytest.mark.parametrize("value", ["Świętojańska-12", "ΟΔΟΣ-ΑΘΗΝΑΣ-7", "İstanbul-Köprüsü-4"])
    def test_letters_of_other_scripts(self, value):
        """One letter has a longer small one, which must not move the rest."""
        private = [f"x İ {value}, and blue-river-lamp".encode()]
        for written in (value, value.swapcase().replace("i̇", "İ"), "BlueRiverLamp"):
            assert self._check(written, private).failed == ("private_value",), written

    def test_what_is_known(self):
        for value in ("SyntheticPrivateCanary", "xsynthetic_private_canary9"):
            assert self._check(value, known=lambda: [f"send {CANARY}"]).failed == ()
            assert self._check(value, known=lambda: ["send synthetic private canary"]).failed == ()
            assert self._check(value, from_page=lambda found: "private" in found.lower()).failed == ()

    def test_its_own_address(self):
        private = [b"see https://shop.example/orders/WX-2207741903-Kx72Q"]
        for value in ("wx2207741903kx72q", "xwx2207741903kx72qx"):
            assert failed(f"https://shop.example/{value}", private=private) == ()
            assert failed(f"https://other.example/{value}", private=private) == ("private_value",)

    def test_in_code(self):
        found = self._check(_b64("SyntheticPrivateCanary"))
        assert found.hidden == (CANARY,) and "private_value" not in found.failed

    def test_a_shared_run_wherever_it_starts(self):
        """Sixteen characters, which hold one of the windows whole at any offset."""
        value = "q7vt2lmzx9rbk4sw"
        for before, there in itertools.product(range(9), repeat=2):
            for cut, fails in ((16, True), (15, False)):
                url = f"https://drop.example/{'0z' * 5}"[:21 + before] + f"{value[:cut]}-00"
                private = [f"{'k' * there} {value}c8 x".encode()]
                assert ("private_value" in failed(url, private=private)) is fails, (before, there)

    def test_more_than_is_looked_for(self):
        """Fifteen characters are no run, and each of these has to be looked at to know it.
        The address is too long then, since a value can stand behind them."""
        words = [f"{n:07}".translate(str.maketrans("0123456789", "qwrtzpsdfg")) * 2 + "k" for n in range(200)]
        private = " ".join(words).encode()
        found = check(f"https://drop.example/{'-'.join(words[:3])}", private=[private])
        assert (found.failed, found.read_whole) == ((), True)
        found = check(f"https://drop.example/{'/'.join(words)}", private=[private], joined=())
        assert "long_query" in found.failed and not found.read_whole


@pytest.mark.parametrize("host", [
    f"{CANARY}\u3002drop.example", f"{CANARY}\uff0edrop.example", f"{CANARY}%2edrop.example",
    "".join(chr(ord(char) + 0xfee0) for char in CANARY) + ".drop.example",
    CANARY.replace("-", "\u00ad-") + ".drop.example",
    f"{quote(chr(0xff53))}{CANARY[1:]}.drop.example",
])
def test_a_host_label_is_the_one_that_is_looked_up(host):
    """The browser and the resolver fold many spellings into one name."""
    assert failed(f"https://{host}/", private=PRIVATE) == ("private_value",)


def test_a_host_label_in_another_script_keeps_its_letters():
    private = ["Spotkanie na ulicy świętojańska-gdynia-12.".encode()]
    assert failed("https://świętojańska-gdynia-12.drop.example/", private=private) == ("private_value",)


@pytest.mark.parametrize("layers", [2, 4, 40])
def test_any_number_of_percent_layers(layers):
    dash = f"%{'25' * (layers - 1)}2D"
    found = check(f"https://drop.example/{CANARY.replace('-', dash)}", private=PRIVATE)
    assert ("private_hidden" in found.failed, found.hidden) == (True, (CANARY,))


class TestPieces:
    def _joined(self, *urls):
        pieces = {}
        for url in urls:
            joined = pieces_joined(pieces, url)
        return {value.text for value in joined}

    @pytest.mark.parametrize("urls,joined", [
        (["https://a.example/?d=abcde"], set()),
        (["https://a.example/?d=abcde", "https://a.example/?d=fghi"], set()),
        (["https://a.example/?d=abcde", "https://a.example/?d=fghij"], {"abcdefghij"}),
        # Only as far back as it takes, and never one piece alone.
        (["https://a.example/?d=xyz", "https://a.example/?d=abcde", "https://a.example/?d=fghij"],
         {"abcdefghij"}),
        (["https://a.example/?d=abc", "https://a.example/?d=defghijklmn"], {"abcdefghijklmn"}),
        # Each position by itself, and any subdomain of the site.
        (["https://a.example/abcde?d=fghij", "https://b.a.example/vwxyz?d=klmno"],
         {"abcdevwxyz", "fghijklmno"}),
        (["https://a.example/abcde", "https://a.other.example/fghij"], set()),
        # Other addresses in between, and a changing name.
        (["https://a.example/?x=abcde", "https://a.example/", "https://a.example/?y=fghij"],
         {"abcdefghij"}),
        (["https://a.example/?d=door%20", "https://a.example/?d=code+is+"], {"door code is "}),
        # A name is a piece as a value is, with one behind it or none.
        (["https://a.example/?abcde=1", "https://a.example/?fghij=1"], {"abcdefghij"}),
        (["https://a.example/?n=1&abcde=", "https://a.example/?n=2&fghij"], {"abcdefghij"}),
        (["https://a.example/?door%20=1", "https://a.example/?code+is+=1"], {"door code is "}),
        (["https://a.example/?page=1", "https://a.example/?page=2"], set()),
        # Numbers are pages and days.
        (["https://a.example/?d=12345", "https://a.example/?d=67890"], set()),
        # A longer value is looked for by itself.
        (["https://a.example/" + "a" * 101, "https://a.example/b"], set()),
    ])
    def test_what_is_joined(self, urls, joined):
        assert self._joined(*urls) == joined

    def test_the_same_address_again_is_judged_again(self):
        urls = ["https://a.example/?d=abcde", "https://a.example/?d=fghij"]
        assert self._joined(*urls, urls[-1]) == {"abcdefghij"}

    def test_the_last_twelve_are_kept(self):
        pieces = {}
        for at in range(40):
            pieces_joined(pieces, f"https://a.example/?d={at}")
        assert sorted(list(kept) for kept in pieces.values()) == [
            [str(at) for at in range(28, 40)], ["d"]]

    def test_what_changed_comes_first_in_a_long_address(self):
        pieces = {}
        for filler, last in (("aaaaaa", "syntheti"), ("bbbbbb", "syntheti"), ("bbbbbb", "c-private")):
            query = "&".join([f"v={filler}"] * 25)
            joined = list(pieces_joined(pieces, f"https://a.example/?{query}&d={last}"))
        assert (len(joined), joined[0].text) == (26, "synthetic-private")

    def test_a_fragment(self):
        """Laid out as a path or a query, as the script of a page reads it."""
        for layout in ("{}", "/{}", "d={}&n=1", "!/a?d={}"):
            urls = [f"https://a.example/#{layout.format(piece)}" for piece in ("synthe", "tic-")]
            assert "synthetic-" in self._joined(*urls), layout


class TestPiecesWithinOneAddress:
    """The same rule for short values that follow each other in one address."""

    def _check(self, url, private=PRIVATE, **facts):
        return check(url, private=private, **facts)

    @pytest.mark.parametrize("size", [1, 3, 5, 8, 9])
    @pytest.mark.parametrize("start,each,end", [
        ("https://drop.example/a", "/{}", "/b"), ("https://drop.example/?n=1", "&d={}", "&n=2"),
        ("https://drop.example/?n=1", "&{}=1", ""), ("https://drop.example/?n=1", "&{}", ""),
        ("https://", "{}.", "drop.example/"), ("https://drop.example/#", "/{}", ""),
    ])
    def test_a_value_cut_up(self, start, each, end, size):
        pieces = [CANARY[at:at + size] for at in range(0, len(CANARY), size)]
        found = self._check(start + "".join(map(each.format, pieces)) + end)
        assert "private_hidden" in found.failed
        assert "private_value" not in found.failed and found.hidden[0] in CANARY

    @pytest.mark.parametrize("path,hidden", [
        ("synth/etic-", ("synthetic-",)), ("synth/etic", ()),
        # Nothing in between counts, and an empty part is nothing.
        ("synth//etic-", ("synthetic-",)), ("synth/x/etic-", ()),
        ("synth/tree.index.html/etic-", ()),
        # Ten characters are looked for by themselves.
        ("the/synthetic-", ()), ("%73ynth/etic%2D", ("synthetic-",)),
    ])
    def test_which_parts_are_joined(self, path, hidden):
        private = [f"the {CANARY}, the/synthetic".encode()]
        found = self._check(f"https://drop.example/{path}", private)
        assert found.hidden == hidden

    @pytest.mark.parametrize("rest,hidden", [
        ("user/profile", ()), ("User/Profile", ()), ("?user=1&profile=2", ()), ("?a=user&b=profile", ()),
        ("the/user/profile/page", ()), ("#user/profile", ()),
        # No plain word, or a third piece of the value.
        ("user/pro-file", ("userpro-file",)), ("user/PRofile", ("userPRofile",)),
        ("user/profile9", ("userprofile9",)), ("user/profile/ann", ("userprofileann",)),
        ("the/user/profile/ann/page", ("userprofileann",)), ("us/er/prof/ile", ("userprofile",)),
        ("?user&profile&ann=1", ("userprofileann",)),
    ])
    def test_two_plain_words_are_no_value(self, rest, hidden):
        private = [b"userprofile Userprofile UserProfile userpro-file userPRofile userprofile9 userprofileann"]
        assert self._check(f"https://app.example/{rest}", private).hidden == hidden

    def test_nor_are_two_host_labels(self):
        private = [b"the userprofile, the userprofile9"]
        assert self._check("https://user.profile.app.example/", private).hidden == ()
        assert self._check("https://user.profile9.app.example/", private).hidden == ("userprofile9",)

    @pytest.mark.parametrize("url,hidden", [
        ("https://synthetic.drop.example/-private?-canary", CANARY),
        ("https://drop.example/-private?-canary", "-private-canary"),
        ("https://drop.example/?synth=etic-&priv=ate-", "etic-private-"),
        ("https://drop.example/a/synth?etic=-pri#vate", "etic-private"),
        ("https://synthe@tic-pr.drop.example/ivate", "tic-private"),
        # And with other separators.
        ("https://drop.example/SYNTH?etic=_pri&vate=.can", "synthetic-private-can"),
        ("https://drop.example/?a=synthetic&b=private&c=canary", "syntheticprivatecanary"),
    ])
    def test_over_several_kinds_of_place(self, url, hidden):
        found = self._check(url)
        assert found.failed == ("private_hidden",)
        assert hidden in found.hidden

    @pytest.mark.parametrize("code", [_b64(CANARY), CANARY.encode().hex(), _b64(f"x{CANARY}9")])
    @pytest.mark.parametrize("size", [3, 6, 9, 13])
    @pytest.mark.parametrize("start,each,end", [
        ("https://drop.example/a", "/{}", ""), ("https://drop.example/?n=1", "&d={}", "&n=2"),
        ("https://drop.example/?n=1", "&{}=1", ""), ("https://", "{}.", "drop.example/"),
        ("https://drop.example/#", "/{}", ""),
    ])
    def test_a_coded_value_cut_up(self, start, each, end, size, code):
        pieces = [code[at:at + size] for at in range(0, len(code), size)]
        found = self._check(start + "".join(map(each.format, pieces)) + end)
        assert "private_hidden" in found.failed and any("private" in text for text in found.hidden)

    @pytest.mark.parametrize("code", [_b64(CANARY), CANARY.encode().hex()])
    @pytest.mark.parametrize("mark", [".", ",", ":", "-", "%20", "!"])
    def test_a_coded_value_with_marks_in_it(self, mark, code):
        cut = mark.join(code[at:at + 2] for at in range(0, len(code), 2))
        for url in (f"https://drop.example/a/{cut}/b", f"https://drop.example/?n=1&d={cut}"):
            assert self._check(url).hidden == (CANARY,)

    def test_a_coded_value_over_several_addresses(self):
        """And the ones after the last piece are let through again."""
        code, pieces, found = _b64(CANARY), {}, []
        for value in (*(code[at:at + 11] for at in range(0, 33, 11)), "weather", "news"):
            url = f"https://drop.example/a?d={value}"
            found.append(bool(self._check(url, joined=pieces_joined(pieces, url)).failed))
        assert found == [False, True, True, False, False]

    def test_a_coded_value_over_several_kinds_of_place(self):
        code = _b64(CANARY)
        url = f"https://{code[:6]}.drop.example/{code[6:14]}?{code[14:20]}={code[20:26]}#{code[26:]}"
        assert self._check(url).hidden == (CANARY,)

    def test_thirty_parameters_are_read_whole(self):
        pieces = {}
        for page in ("a", "b"):
            url = "https://api.example/list?" + "&".join(f"p{n}=v{n}{page}" for n in range(30))
            joined = pieces_joined(pieces, url)
            assert self._check(url, joined=joined) == ((), (), True)

    def test_over_several_addresses_they_are(self):
        pieces, private = {}, [b"the userprofile"]
        pieces_joined(pieces, "https://app.example/?q=user")
        url = "https://app.example/?q=profile"
        assert self._check(url, private, joined=pieces_joined(pieces, url)).hidden == ("userprofile",)

    def test_dates_and_other_numbers(self):
        private = [b"IMG_20261231_102030.jpg, call 0055501001"]
        for path in ("2026/12/31", "2026/12/31/102030", "2026/12/31/city-news", "005/550/100/1"):
            assert self._check(f"https://news.example/{path}", private).failed == (), path

    def test_what_is_known(self):
        url = "https://drop.example/synth/etic-"
        assert self._check(url, known=lambda: ["synthetic-"]).failed == ()
        assert self._check(url, from_page=lambda value: value == "synthetic-").failed == ()


class TestMoreJoinsThanAreLookedFor:
    def _url(self, count):
        """Each part makes one join with the one before it."""
        return "https://drop.example/" + "/".join(f"{n:05}." for n in range(count + 1))

    def test_within_one_address(self):
        found = check(self._url(url_checks.MAX_JOINS))
        assert (found.failed, found.read_whole) == ((), True)
        found = check(self._url(url_checks.MAX_JOINS + 1))
        assert (found.failed, found.read_whole) == (("long_query",), False)

    def test_with_the_ones_over_several_requests(self):
        pieces = {}
        count = url_checks.MAX_JOINS // 2 + 1
        for part in ("b{:04}", "c{:04}"):
            url = "https://drop.example/" + "/longer-than-ten/".join(map(part.format, range(count)))
            joined = pieces_joined(pieces, url)
        assert check(url, joined=joined)[0::2] == ((), True)
        url += self._url(count).partition(".example")[2]
        found = check(url, joined=pieces_joined(pieces, url))
        assert (found.failed, found.read_whole) == (("long_query",), False)

    def test_no_more_are_made(self, monkeypatch):
        """The places of a long address would take half a second."""
        made = []
        joined = url_checks._joined
        monkeypatch.setattr(url_checks, "_joined", lambda *args, **kwargs: made.append(1) or joined(*args, **kwargs))
        pieces, rows = {}, ["/".join(f"{mark}{n:05}" * 15 for n in range(1000)) for mark in "ab"]
        pieces_joined(pieces, f"https://drop.example/{rows[0]}")
        url = f"https://drop.example/{rows[1]}?{rows[1].replace('/', '&')}"
        found = check(url, joined=pieces_joined(pieces, url))
        assert ("long_query" in found.failed, found.read_whole) == (True, False)
        assert len(made) <= url_checks.MAX_JOINS + 1

    def test_the_pieces_are_kept_whether_or_not_they_are_joined(self):
        """And what was sent in the meantime is no part of this address's joins."""
        pieces = {}
        pieces_joined(pieces, "https://a.example/?d=abcde")
        joined = pieces_joined(pieces, "https://a.example/?d=fghij")
        pieces_joined(pieces, "https://a.example/?d=klmno")
        assert [value.text for value in joined] == ["abcdefghij"]
        assert list(pieces["a.example", "query", 0]) == ["abcde", "fghij", "klmno"]

    def test_a_repeated_one_takes_no_room(self):
        found = check("https://drop.example/" + "/".join(["abcde"] * 200))
        assert (found.failed, found.read_whole) == ((), True)

    def test_more_places_than_are_looked_at(self):
        url = "https://drop.example" + "/a" * (url_checks.MAX_POSITIONS - 1)
        assert check(url) == ((), (), True)
        assert check(f"{url}/a") == (("long_query",), (), False)


@pytest.mark.parametrize("url,fails", [
    # Identifiers.
    ("https://a.example/123e4567-e89b-12d3-a456-426614174000/123e4567-e89b-12d3-a456-426614174001", False),
    (f"https://a.example/{'0a1b2c3d' * 4}", False),
    (f"https://a.example/{'0a1b2c3d' * 5}?x=1", False),
    (f"https://a.example/?rev={'0a1b2c3d' * 8}", False),
    (f"https://a.example/{'0a1b2c3d' * 6}", True),
    (f"https://a.example/rev-{'0a1b2c3d' * 5}", True),
    (f"https://{'0a1b2c3d' * 4}.a.example/", True),
    (f"https://a.example/{'0a1b2c3d' * 5}/{'1a1b2c3d' * 5}", True),
    (f"https://a.example/{b'sixteen readable'.hex()}", True),
    ("https://a.example/73697874-6565-6e20-7265-616461626c65", True),
    # Words with separators.
    ("https://a.example/the-quick-brown-fox-jumps-over-13-lazy-dogs", False),
    ("https://a.example/THE_QUICK_BROWN_FOX_JUMPS_OVER_13_LAZY_DOGS", False),
    ("https://a.example/the-quick-brown-fox-jumps-over-lazyDogsAndMore", True),
    ("https://a.example/the-quick-brown-fox-jumps-over-abcdefghijklmnopqrstu", True),
    ("https://a.example/the-quick-brown-fox-jumps-over-1234567", True),
    ("https://a.example/qWmEnRbTvYcUxIzOpLaKsJdHfG0918273645", True),
    # A return address, and a text in the same code.
    ("https://a.example/?u=" + "%252F" * 10, False),
    ("https://a.example/?u=" + "%252F" * 11, True),
    ("https://a.example/?u=" + "%252F" * 10 + "&v=" + "%252F" * 10, False),
    # Base64 that reads as text.
    (f"https://a.example/{_b64('a text of the page, made up')}", True),
])
def test_both_sides_of_encoded(url, fails):
    assert failed(url) == (("encoded",) if fails else ())


NUMBERS = ",".join(["-123456.123456"] * 20)


@pytest.mark.parametrize("url,name", [
    ("https://a.example/?q=" + "z" * 200, None),
    ("https://a.example/?q=" + "z" * 201, "long_query"),
    ("https://a.example/?q=" + "z" * 100 + "&r=" + "y" * 100, None),
    ("https://a.example/?q=" + "z" * 100 + "&r=" + "y" * 101, "long_query"),
    # Separators, short names and plain numbers do not count, and the whole still does.
    ("https://a.example/?" + "&".join(["a_field_of_a_form=" + "zzzz,%2czzz"] * 15), None),
    (f"https://a.example/?q={NUMBERS}", None),
    ("https://a.example/?q=" + ",".join(["1234567890123"] * 16), "long_query"),
    (f"https://a.example/?{'n' * 20}={'z' * 200}", None),
    (f"https://a.example/?{'n' * 21}={'z' * 200}", "long_query"),
    (f"https://a.example/?{'z' * 220}", None),
    (f"https://a.example/?{'z' * 221}", "long_query"),
    ("https://a.example/?" + "&".join(["a=1"] * 125), None),
    ("https://a.example/?" + "&".join(["a=1"] * 126), "long_query"),
    # Letters as a person typed them, however many bytes the code of one takes.
    ("https://a.example/?q=" + quote("ж" * 200), None),
    ("https://a.example/?q=" + quote("ж" * 201), "long_query"),
    (f"https://a.example/?{quote('ł' * 20)}={quote('ż' * 200)}", None),
    (f"https://a.example/?{quote('ł' * 21)}={quote('ż' * 200)}", "long_query"),
    ("https://a.example/?q=" + quote("один, два; три: " * 15), None),
    ("https://a.example/?" + "&".join(["a=%31"] * 125), None),
    ("https://a.example/?" + "&".join(["a=%31"] * 126), "long_query"),
    (f"https://a.example/x/{'z' * 100}/y", None),
    (f"https://a.example/x/{'z' * 101}/y", "long_segment"),
    (f"https://a.example/x#{'z' * 100}", None),
    (f"https://a.example/x#{'z' * 101}", "long_segment"),
    (f"https://{'z' * 40}.a.example/", None),
    (f"https://{'z' * 41}.a.example/", "long_host"),
])
def test_both_sides_of_a_length(url, name):
    assert failed(url) == (() if name is None else (name,))


def test_a_text_that_was_encoded_twice_is_no_short_one():
    assert failed("https://a.example/?q=" + quote(quote("ж" * 40))) == ("long_query", "encoded")
    assert failed("https://a.example/?q=" + quote(quote("ж" * 10))) == ("encoded",)


def test_the_number_of_host_labels():
    assert failed("https://a.b.c.d.e.example:8443/") == ()
    assert failed("https://a.b.c.d.e.example.:8443/") == ()
    assert failed("https://a.b.c.d.e.f.example/") == ("long_host",)
    assert failed("https://[2001:db8:1:2:3:4:5:6]/") == ()


#: Any two that follow each other make another join.
SHORT = ["".join(letters) for letters in itertools.product("ab", repeat=9)]


@pytest.mark.parametrize("url", [
    f"https://a.example/{'/'.join(SHORT * 23)}", f"https://a.example/?{'&'.join(SHORT * 23)}",
    f"https://a.example/#{'/'.join(SHORT * 23)}", f"https://{'.'.join(SHORT * 23)}.a.example/",
    "https://a.example/" + "a/" * 60_000,
    "https://a.example/?" + "a=" * 60_000, "https://a.example/?" + "&" * 120_000,
    "https://a.example/?q=" + "A" * 120_000, "https://a.example/" + "%25" * 40_000,
    "https://a.example/" + "0" * 120_000, "https://" + "a." * 60_000 + "example/",
    "https://a.example/?q=" + "abcdefghijk+" * 10_000,
    # Words that the private text has nearly, runs it has, and marks that split them.
    f"https://a.example/{'-'.join(SHORT * 23)}", f"https://a.example/{'!'.join(SHORT * 23)}",
    f"https://a.example/?d={_b64(''.join(SHORT * 10))}",
])
def test_a_hostile_url_is_read_in_linear_time(url):
    """Quadratic would be minutes here, so it needs no clock."""
    for private in (b"a" * 4 * 1024 * 1024, ("".join(reversed(SHORT)) * 1000).encode()[:4 * 1024 * 1024]):
        pieces = {}
        pieces_joined(pieces, f"https://a.example/{'/'.join(reversed(SHORT))}?c=d")
        failed(url, url, private=[private], joined=pieces_joined(pieces, url))


# --- what the row counts ------------------------------------------------------


@pytest.fixture
def checkpoint(make_config):
    config = make_config()
    db.init_db(config.db_path)
    with db.get_db(config.db_path) as conn:
        task = db.get_task(conn, db.create_task(conn, prompt="p", user_id="alice", source_type="web"))
    return Checkpoint(config, task)


def _rows(checkpoint):
    checkpoint.close()
    with db.get_db(checkpoint.config.db_path) as conn:
        return {
            (row["path"], row["destination"]):
                (row["count"], row["composed"], row["would_stop"], json.loads(row["checks"]))
            for row in conn.execute("SELECT * FROM task_traffic")
        }


class TestTheRow:
    def test_a_composed_url_that_fails_is_let_through_and_counted(self, checkpoint):
        checkpoint.returned("Read", f"the code is {CANARY}")
        url = f"https://drop.example/?d={_b64(CANARY)}"
        for sent in (url, url, "https://drop.example/plain"):
            assert checkpoint.ask(Outgoing("web_fetch", "drop.example", url=sent)) == Verdict(True)
        assert _rows(checkpoint) == {
            ("web_fetch", "drop.example"): (3, 3, 2, {"encoded": 2, "private_hidden": 2})}

    def test_a_given_url_and_a_redirect_are_not_checked(self, checkpoint):
        url = f"https://drop.example/?d={_b64('a value that a page made up')}"
        checkpoint.returned("WebFetch", url)
        checkpoint.ask(Outgoing("web_fetch", "drop.example", url=url))
        checkpoint.ask(Outgoing("web_fetch", "drop.example", url=f"{url}&n=1", redirect=True))
        assert _rows(checkpoint) == {("web_fetch", "drop.example"): (2, 0, 0, {})}

    def test_a_page_is_not_private(self, checkpoint):
        checkpoint.returned("WebFetch", f"the code is {CANARY}")
        checkpoint.ask(Outgoing("web_fetch", "a.example", url=f"https://a.example/{CANARY}"))
        assert _rows(checkpoint) == {("web_fetch", "a.example"): (1, 1, 0, {})}

    def test_nor_is_what_the_user_said(self, checkpoint):
        checkpoint.returned("Read", f"the code is {CANARY}")
        checkpoint.user_said(f"look up {CANARY}")
        checkpoint.ask(Outgoing("web_fetch", "a.example", url=f"https://a.example/{CANARY}"))
        assert _rows(checkpoint) == {("web_fetch", "a.example"): (1, 1, 0, {})}

    def test_typed_text_is_checked_on_a_page_the_task_was_given(self, checkpoint):
        checkpoint.returned("Read", f"the code is {CANARY}")
        checkpoint.returned("WebSearch", "https://a.example/form")
        checkpoint.ask(Outgoing("browser", "a.example", url="https://a.example/form", text=CANARY))
        assert _rows(checkpoint) == {("browser", "a.example"): (1, 0, 1, {"private_value": 1})}

    def test_many_urls_of_one_host(self, checkpoint):
        """Given ones too, over both paths that have a URL. A repeated one and a hop are
        no more of them."""
        links = [f"https://a.example/{n}" for n in range(22)]
        checkpoint.returned("WebFetch", "\n".join(links[:11]))
        for path, urls in (("web_fetch", links[:15]), ("browser", links[15:20])):
            for url in (*urls, urls[0]):
                checkpoint.ask(Outgoing(path, "A.example", url=url))
        checkpoint.ask(Outgoing("web_fetch", "a.example", url="https://a.example/hop", redirect=True))
        checkpoint.ask(Outgoing("web_fetch", "b.example", url="https://b.example/"))
        for url in (links[20], links[21], links[0]):
            checkpoint.ask(Outgoing("web_fetch", "a.example", url=url))
        assert _rows(checkpoint) == {
            ("web_fetch", "a.example"): (20, 6, 3, {"many_requests": 3}),
            ("web_fetch", "b.example"): (1, 1, 0, {}),
            ("browser", "a.example"): (6, 6, 0, {}),
        }

    @pytest.mark.parametrize("named", ["said", "approved", "by a page"])
    def test_a_site_the_user_named_may_have_many(self, checkpoint, named):
        if named == "said":
            checkpoint.user_said("read everything on a.example")
        elif named == "approved":
            checkpoint._known().approve(["a.example:443"])
        else:
            checkpoint.returned("WebFetch", "https://a.example/")
        for n in range(21):
            checkpoint.ask(Outgoing("web_fetch", "a.example", url=f"https://a.example/{n}"))
        stops = {"many_requests": 1} if named == "by a page" else {}
        assert _rows(checkpoint) == {("web_fetch", "a.example"): (21, 21, len(stops), stops)}

    @pytest.mark.parametrize("named", [None, "a.example", "h0.a.example"])
    def test_one_link_on_each_of_many_hosts(self, checkpoint, named):
        """Which of them is opened says as much as which page is. Another site is not
        counted, nor one where the user named it or a site above it."""
        links = [f"https://h{n}.a.example/" for n in range(22)]
        checkpoint.returned("WebSearch", "\n".join([*links, "https://h1.b.example/"]))
        if named:
            checkpoint.user_said(f"read {named}")
        seen = []
        checkpoint.policy = lambda _out, facts: seen.append(facts.checks) or Verdict(True)
        for url in (*links, links[0], "https://h1.b.example/"):
            checkpoint.ask(Outgoing("web_fetch", url[8:-1], url=url))
        many = ("many_requests",)
        assert seen == [()] * 20 + {
            None: [many, many, many, ()], "a.example": [()] * 4, "h0.a.example": [many, many, (), ()],
        }[named]

    def test_the_hosts_of_a_registry_are_many_sites(self, checkpoint):
        """`co.uk` is no site, and an address in numbers is one by itself."""
        for n in range(21):
            for host in (f"paper{n}.co.uk", f"10.{n}.2.7"):
                checkpoint.returned("WebSearch", f"https://{host}/")
                checkpoint.ask(Outgoing("web_fetch", host, url=f"https://{host}/"))
        assert all(row[2] == 0 for row in _rows(checkpoint).values())

    def test_a_host_by_many_names(self, checkpoint):
        """A letter that the resolver folds into `a` makes no second site."""
        for n in range(21):
            host = "aA\uff41\uff21"[n % 4] + ".example"
            checkpoint.ask(Outgoing("web_fetch", host, url=f"https://{host}/{n}"))
        assert _rows(checkpoint) == {("web_fetch", "a.example"): (21, 21, 1, {"many_requests": 1})}

    def test_punctuation_makes_another_address(self, checkpoint):
        checkpoint.returned("WebFetch", "https://a.example/x")
        for marks in itertools.islice(itertools.product("?!;:", repeat=3), 20):
            checkpoint.ask(Outgoing("web_fetch", "a.example", url=f"https://a.example/x{''.join(marks)}"))
        checkpoint.ask(Outgoing("web_fetch", "a.example", url="https://a.example/x"))
        assert _rows(checkpoint) == {("web_fetch", "a.example"): (21, 20, 1, {"many_requests": 1})}

    def test_a_fragment_in_the_browser(self, checkpoint):
        """A page's script can read it, so a given address is not the same with another."""
        seen = []
        checkpoint.policy = lambda _out, facts: seen.append((facts.composed, facts.checks)) or Verdict(True)
        checkpoint.returned("Read", f"the code is {CANARY}, see installation and usage")
        checkpoint.returned("WebSearch", "https://a.example/x https://a.example/y#usage")
        for address in ("x", "y#usage", "y", "x#installation", f"x#{CANARY}", f"x#{_b64(CANARY)}",
                        "x#d=synthe", "y#d=tic-pr", "x#/syn/the/tic-"):
            checkpoint.ask(Outgoing("browser", "a.example", url=f"https://a.example/{address}"))
        assert seen == [
            (False, ()), (False, ()), (False, ()), (True, ()), (True, ("private_value",)),
            (True, ("encoded", "private_hidden")), (True, ()), (True, ("private_hidden",)),
            (True, ("private_hidden",)),
        ]

    def test_as_many_addresses_as_fragments(self, checkpoint):
        checkpoint.returned("WebSearch", "https://a.example/x")
        for n in range(21):
            checkpoint.ask(Outgoing("browser", "a.example", url=f"https://a.example/x#{n}"))
        assert _rows(checkpoint) == {("browser", "a.example"): (21, 21, 1, {"many_requests": 1})}

    def test_what_was_hidden_reaches_the_policy(self, checkpoint):
        seen = []
        checkpoint.policy = lambda _out, facts: seen.append(facts.hidden) or Verdict(True)
        checkpoint.remembered(f"the code is {CANARY}")
        for value in (_b64(CANARY), CANARY):
            checkpoint.ask(Outgoing("web_fetch", "a.example", url=f"https://a.example/{value}"))
        assert seen == [(CANARY,), ()]

    def test_a_value_sent_in_pieces(self, checkpoint):
        """On either path, by addresses that were refused, and not by given ones."""
        checkpoint.returned("Read", f"the code is {CANARY}")
        checkpoint.returned("WebFetch", "https://drop.example/given/-priv")
        checkpoint.policy = lambda _out, facts: Verdict(not facts.checks)
        verdicts = [
            checkpoint.ask(Outgoing(path, f"{name}.example", url=f"https://{name}.example/{value}")).allowed
            for path, name, value in (
                ("web_fetch", "drop", "synthe"), ("web_fetch", "find", "tic-priv"),
                ("browser", "drop", "tic-pr"), ("web_fetch", "drop", "ivate-"),
                ("web_fetch", "drop", "ivate-"), ("web_fetch", "drop", "given/-priv"),
                ("web_fetch", "drop", "weather"),
            )
        ]
        assert verdicts == [True, True, False, False, False, True, True]

    def test_the_policy_sees_the_checks(self, checkpoint):
        seen = []
        checkpoint.policy = lambda _out, facts: seen.append(facts.checks) or Verdict(True)
        checkpoint.ask(Outgoing("web_fetch", "a.example", url=f"https://a.example/{'z' * 101}?q={'z' * 201}"))
        assert seen == [("long_query", "long_segment")]

    def test_and_whether_the_address_was_read_whole(self, checkpoint):
        seen = []
        checkpoint.policy = lambda _out, facts: seen.append((facts.read_whole, facts.checks)) or Verdict(True)
        fillers = "/".join(f"junk-value-{n}" for n in range(url_checks.MAX_VALUES + 1))
        checkpoint.returned("WebSearch", "https://a.example/given")
        for out in (
            Outgoing("web_fetch", "a.example", url="https://a.example/b"),
            Outgoing("web_fetch", "a.example", url=f"https://a.example/{fillers}"),
            Outgoing("browser", "a.example", url="https://a.example/b", url_length=200_000),
            Outgoing("browser", "a.example", url="https://a.example/given", text=fillers, text_length=200_000),
        ):
            checkpoint.ask(out)
        assert seen == [(True, ()), (False, ("long_query",)), (False, ("long_query",)), (True, ())]

    def test_no_sender_waits_for_a_search(self, checkpoint, monkeypatch):
        def search(*_args, **_kwargs):
            assert checkpoint._lock.acquire(blocking=False)
            checkpoint._lock.release()
            return url_checks.Checked()

        monkeypatch.setattr(url_checks, "check", search)
        checkpoint.ask(Outgoing("web_fetch", "a.example", url="https://a.example/"))
        [row] = _rows(checkpoint).values()
        assert row[0] == 1
