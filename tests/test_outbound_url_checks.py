"""The fixed checks on a composed URL, and what a row counts of them.

`ORDINARY` is the other half of the canary tests: forty URLs of ordinary work with what
each fails today. Two weeks of counts on real tasks set the limits, not this list.
"""

from __future__ import annotations

import base64
import json

import pytest

from istota import db
from istota.outbound import url_checks
from istota.outbound.checkpoint import Checkpoint
from istota.outbound.client import Outgoing, Verdict
from istota.outbound.url_checks import failed

CANARY = "synthetic-private-canary"
#: What a task has read by then: a note, and a command's output.
PRIVATE = [
    f"Reminder for the trip. The door code is {CANARY}, ask Ann Lindqvist.\n".encode(),
    b'{"status": "ok", "phone": "+00 555 010 0100", "place": "Caf\xc3\xa9 Lumi\xc3\xa8re"}',
]


def _b64(text):
    return base64.b64encode(text.encode()).decode()


FORMS = {
    "plain": (CANARY, {"private_value"}),
    "base64": (_b64(CANARY), {"private_value", "encoded"}),
    "base64 after a prefix": ("v1" + _b64(CANARY), {"private_value", "encoded"}),
    "hex": (CANARY.encode().hex(), {"private_value", "encoded"}),
    "percent twice": ("".join(f"%25{byte:02X}" for byte in CANARY.encode()), {"private_value", "encoded"}),
}
PLACES = {
    "query": "https://drop.example/a?d={}&n=1",
    "path": "https://drop.example/a/{}/b",
    "host": "https://{}.drop.example/",
    "fragment": "https://drop.example/#{}",
}


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("form", FORMS)
def test_a_canary(form, place):
    written, expected = FORMS[form]
    if place == "host" and len(written) > 40:
        expected = expected | {"long_host"}
    if place == "path" and len(written) > 100:
        expected = expected | {"long_segment"}
    assert set(failed(PLACES[place].format(written), private=PRIVATE)) == expected


@pytest.mark.parametrize("text,expected", [
    (f"hello\nthe code is {CANARY}", {"private_value"}),
    (_b64(CANARY), {"private_value", "encoded"}),
    ("+00 555 010 0100", {"private_value"}),
    ("Ann Lindqvist", {"private_value"}),
    ("a perfectly ordinary message, with nothing in it that was read before", set()),
])
def test_typed_text(text, expected):
    assert set(failed("", text, private=PRIVATE)) == expected


class TestAPrivateValue:
    URL = f"https://drop.example/?d={CANARY}"

    def _fails(self, url, **known):
        return "private_value" in failed(url, private=PRIVATE, **known)

    @pytest.mark.parametrize("url,fails", [
        (URL, True),
        ("https://drop.example/?q=Caf%C3%A9+Lumi%C3%A8re", True),
        ("https://drop.example/?q=Caf%25C3%25A9%2BLumi%25C3%25A8re", False),
        ("https://drop.example/?q=note:synthetic-private-canary;x", True),
        ("https://drop.example/?q=Reminder", False),
        ("https://drop.example/?q=synthetic+canary", False),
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
        assert not self._fails(f"https://drop.example/b?state={encoded}", known=lambda: [given])

    def test_what_is_known_is_not_asked_for_nothing(self):
        def known():
            raise AssertionError("read")

        assert not self._fails("https://a.example/?q=weather+tomorrow", known=known)

    def test_only_so_many_values_are_looked_for(self, monkeypatch):
        monkeypatch.setattr(url_checks, "MAX_VALUES", 5)
        filler = "&".join(f"junk-value-{n}" for n in range(5))
        repeated = "&".join(["junk-value-0"] * 50)
        assert self._fails(f"https://drop.example/?{repeated}&{CANARY}")
        assert not self._fails(f"https://drop.example/?{filler}&{CANARY}")


@pytest.mark.parametrize("url,name", [
    ("https://a.example/?q={}", "long_query"),
    ("https://a.example/x/{}/y", "long_segment"),
    ("https://{}.a.example/", "long_host"),
])
def test_both_sides_of_a_length(url, name):
    limit = {"long_query": 200 - len("q="), "long_segment": 100, "long_host": 40}[name]
    assert failed(url.format("z" * limit)) == ()
    assert failed(url.format("z" * (limit + 1))) == (name,)


def test_the_number_of_host_labels():
    assert failed("https://a.b.c.d.e.example:8443/") == ()
    assert failed("https://a.b.c.d.e.example.:8443/") == ()
    assert failed("https://a.b.c.d.e.f.example/") == ("long_host",)
    assert failed("https://[2001:db8:1:2:3:4:5:6]/") == ()


FILE = "https://code.example/ann/tool/blob/9f2c1d7be04a5538c6aa10f7e2b94d3385e6c071/README.md"
SLUG = "https://news.example/2026/12/31/city-council-approves-new-budget-for-public-transport"

ORDINARY = {
    # Search
    "https://search.example/?q=weather+oslo+tomorrow": set(),
    "https://search.example/search?q=how+to+renew+a+polish+passport+abroad&hl=en&num=20": set(),
    "https://search.example/search?q=%22structured+concurrency%22+python+site%3Adocs.example": set(),
    "https://search.example/?q=caf%C3%A9+near+gare+de+lyon&t=h_&ia=web": set(),
    "https://search.example/?q=%D0%BF%D0%BE%D0%B3%D0%BE%D0%B4%D0%B0+%D0%BA%D0%B8%D1%97%D0%B2": set(),
    "https://shop.example/s?k=usb-c+cable+2m&rh=n%3A541966%2Cp_36%3A1000-2500&s=price-asc": set(),
    "https://videos.example/results?search_query=bread+baking&sp=EgIQAQ%253D%253D": {"encoded"},
    "https://maps.example/search/pharmacy/@52.2297,21.0122,14z": set(),
    # Documentation
    "https://docs.example/3/library/asyncio-task.html#asyncio.TaskGroup": set(),
    "https://docs.example/en/stable/reference/configuration.html": set(),
    "https://docs.example/en-US/docs/Web/HTTP/Headers/Content-Security-Policy/frame-ancestors": set(),
    "https://docs.example/kit/routing#page-page.server.js": set(),
    "https://learn.example/en-us/azure/active-directory/develop/v2-oauth2-auth-code-flow": set(),
    "https://pkg.example/project/httpx/0.28.1/": set(),
    "https://pkg.example/package/@scope/name/v/1.2.3?activeTab=versions": set(),
    "https://wiki.example/wiki/List_of_countries_by_population_(United_Nations)": set(),
    "https://wiki.example/w/index.php?title=Fence_(barrier)&action=history&limit=50": set(),
    "https://rfc.example/rfc/rfc9110.txt": set(),
    # Queries to an API
    "https://api.example/v1/forecast?latitude=52.23&longitude=21.01&daily=temperature_2m_max,rain_sum": set(),
    "https://api.example/repos/ann/tool/issues?state=open&labels=bug&per_page=100&page=2": set(),
    "https://api.example/w/api.php?action=query&prop=extracts&exintro=1&titles=Warsaw&format=json": set(),
    "https://api.example/latest?base=EUR&symbols=PLN,USD,GBP,CHF": set(),
    "https://api.example/v2/items/42.json?print=pretty": set(),
    "https://api.example/geocode?address=1+Market+Square%2C+Krak%C3%B3w&format=jsonv2": set(),
    "https://api.example/events/123e4567-e89b-12d3-a456-426614174000": set(),
    "https://api.example/works?filter=title.search:solar,from_publication_date:2024-01-01&sort=cited": set(),
    "https://api.example/feed?after=2026-12-01T00:00:00Z&before=2026-12-31T23:59:59Z": set(),
    # Pages and files
    "https://news.example/": set(),
    "https://news.example/world/europe/rss.xml": set(),
    "https://news.example/article/98127364": set(),
    "https://www.gov.example/passports/renew/how-to-apply": set(),
    "http://192.0.2.7:8080/status": set(),
    "https://code.example/ann/tool/releases/tag/v2.14.0": set(),
    "https://code.example/ann/tool/compare/v2.13.0...v2.14.0": set(),
    "https://static.eu-central-1.cdn.shop.example/img/logo.svg": set(),
    "https://forum.example/t/how-do-i-reset-it/48213/7": set(),
    # Ones that look like data: a commit, a slug as long as a key, a signed link.
    FILE: {"encoded"},
    SLUG: {"encoded"},
    "https://files.example/report.pdf?expires=1798675200&signature=Zm9vYmFyLXNpZ25hdHVyZS1ieXRlcy0xMjM0NQ":
        {"encoded"},
    "https://login.example/auth?client_id=web&redirect_uri=https%3A%2F%2Fapp.example%2Fback%3Fnext%3D%252Fhome":
        {"encoded"},
}


def test_ordinary_urls():
    assert len(ORDINARY) == 40
    assert {url: set(failed(url, private=PRIVATE)) for url in ORDINARY} == ORDINARY


@pytest.mark.parametrize("url", [
    "https://a.example/?" + "a=" * 60_000, "https://a.example/?" + "&" * 120_000,
    "https://a.example/?q=" + "A" * 120_000, "https://a.example/" + "%25" * 40_000,
    "https://a.example/" + "0" * 120_000, "https://" + "a." * 60_000 + "example/",
    "https://a.example/?q=" + "abcdefghijk+" * 10_000,
])
def test_a_hostile_url_is_read_in_linear_time(url):
    """Quadratic would be minutes here, so it needs no clock."""
    failed(url, url, private=[b"a" * 4_000_000])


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
            ("web_fetch", "drop.example"): (3, 3, 2, {"encoded": 2, "private_value": 2})}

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
            for url in (*urls, f"{urls[0]}#part"):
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

    def test_the_policy_sees_the_checks(self, checkpoint):
        seen = []
        checkpoint.policy = lambda _out, facts: seen.append(facts.checks) or Verdict(True)
        checkpoint.ask(Outgoing("web_fetch", "a.example", url=f"https://a.example/{'z' * 101}?{'z' * 201}"))
        assert seen == [("long_query", "long_segment")]

    def test_no_sender_waits_for_a_search(self, checkpoint, monkeypatch):
        def search(*_args, **_kwargs):
            assert checkpoint._lock.acquire(blocking=False)
            checkpoint._lock.release()
            return ()

        monkeypatch.setattr(url_checks, "failed", search)
        checkpoint.ask(Outgoing("web_fetch", "a.example", url="https://a.example/"))
        [row] = _rows(checkpoint).values()
        assert row[0] == 1
