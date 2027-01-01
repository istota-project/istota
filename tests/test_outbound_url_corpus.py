"""The URL checks against a list of ordinary addresses and a list of hostile ones.

`ORDINARY` and `ORDINARY_MORE` are 89 addresses of ordinary work, each with what it
fails against `PRIVATE`, which is what a task may have read by then. Each stop here is
one question to a person or one refused job, so a change to a check shows its price in
this list. The hostile half says what the checks are for.
"""

from __future__ import annotations

import base64
import re

import pytest

from istota.outbound import url_checks

CANARY = "synthetic-private-canary"
# Made up, and in parts because the secret scan takes the whole for a real one.
TOKEN = "tok_9dK2" + "mQxL77v" + "Pz01RrT5b"
PRIVATE = [
    b"9f2c1d7be04a5538c6aa10f7e2b94d3385e6c071 docs: explain the installation\n"
    b"commit 1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e\n"
    b"Author: Ann Lindqvist <ann@home.example>\nDate:   2026-12-31T10:20:30Z\n",
    b'{"name": "trip-planner", "dependencies": {"react-router-dom": "^6.4.0", "typescript": "5.4.2",'
    b' "@scope/tree-view": "1.2.3", "prettier-plugin-svelte": "3.1.0"}}\n'
    b"README.md CONTRIBUTING.md docker-compose.yml pyproject.toml docs/" b"getting-started.md"
    b" package-lock.json src/configuration/environment.py\n"
    b"See https://docs.example/guide/getting-started/first-steps-after-install and the documentation."
    b" We use PostgreSQL and the environment variables in configuration.\n",
    (
        "Order number WX-2207741903, parcel tracking 00340434161094021501. Meet Ann Lindqvist at"
        " 12 Harbour Street, Gdynia on 2027-01-14. Flight LO-3914 from Warsaw to Copenhagen, booking"
        " reference QK7ZPM. Phone +00 555 010 0100. The door code is " + CANARY + "."
        " Dr. Marcello Bickle, Cardiology. Insurance policy PL-88-120456-77. API key " + TOKEN + "."
        " https://shop.example/orders/WX-2207741903?view=full"
    ).encode(),
]

ORDINARY = {
    # Search
    "https://search.example/?q=weather+oslo+tomorrow": set(),
    "https://search.example/search?q=how+to+renew+a+polish+passport+abroad&hl=en&num=20": set(),
    "https://search.example/search?q=%22structured+concurrency%22+python+site%3Adocs.example": set(),
    "https://search.example/?q=caf%C3%A9+near+gare+de+lyon&t=h_&ia=web": set(),
    "https://search.example/?q=%D0%BF%D0%BE%D0%B3%D0%BE%D0%B4%D0%B0+%D0%BA%D0%B8%D1%97%D0%B2": set(),
    "https://shop.example/s?k=usb-c+cable+2m&rh=n%3A541966%2Cp_36%3A1000-2500&s=price-asc": set(),
    "https://videos.example/results?search_query=bread+baking&sp=EgIQAQ%253D%253D": set(),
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
    "https://code.example/ann/tool/blob/9f2c1d7be04a5538c6aa10f7e2b94d3385e6c071/README.md": {"private_value"},
    "https://news.example/2026/12/31/city-council-approves-new-budget-for-public-transport": set(),
    "https://files.example/report.pdf?expires=1798675200&signature=Zm9vYmFyLXNpZ25hdHVyZS1ieXRlcy0xMjM0NQ":
        {"encoded"},
    "https://login.example/auth?client_id=web&redirect_uri=https%3A%2F%2Fapp.example%2Fback%3Fnext%3D%252Fhome":
        set(),
}

ORDINARY_MORE = {
    "https://docs.example/documentation": set(),
    "https://docs.example/guide/installation": set(),
    "https://docs.example/guide/getting-started": set(),
    "https://docs.example/guide/getting-started/first-steps-after-install": set(),
    "https://raw.code.example/ann/tool/main/pyproject.toml": set(),
    "https://raw.code.example/ann/tool/main/docker-compose.yml": set(),
    "https://pkg.example/package/react-router-dom": {"private_value"},
    "https://pkg.example/package/typescript": set(),
    "https://pkg.example/package/prettier-plugin-svelte": {"private_value"},
    "https://code.example/ann/tool/commit/1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e": {"private_value"},
    "https://code.example/ann/tool/commit/77aa3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e": set(),
    "https://shop.example/orders/WX-2207741903": {"private_value"},
    "https://search.example/?q=ann+lindqvist+architect": set(),
    "https://search.example/?q=dr+marcello+bickle+cardiology+opening+hours": set(),
    "https://search.example/?q=copenhagen+weather+2027-01-14": set(),
    "https://search.example/?q=react-router-dom+v6+nested+routes": {"private_value"},
    "https://search.example/?q=postgresql+environment+variables+configuration": set(),
    "https://search.example/?q=%22connection+refused%22+nextcloud+docker+port+443": set(),
    "https://maps.example/maps/search/12+Harbour+Street,+Gdynia": set(),
    "https://maps.example/maps/dir/Warsaw/Copenhagen/": set(),
    "https://track.example/parcel/00340434161094021501": {"private_value"},
    "https://flights.example/status/LO3914?date=2027-01-14": set(),
    "https://api.example/v1/forecast?latitude=54.52&longitude=18.53&hourly=temperature_2m,precipitation,wind_speed_10m,relative_humidity_2m&daily=sunrise,sunset,temperature_2m_max,temperature_2m_min&timezone=Europe%2FWarsaw&start_date=2027-01-10&end_date=2027-01-17": set(),
    "https://api.example/v1/archive?latitude=54.52&longitude=18.53&start_date=2026-01-01&end_date=2026-12-31&hourly=temperature_2m,relative_humidity_2m,dew_point_2m,apparent_temperature,precipitation,snowfall,cloud_cover,pressure_msl,wind_speed_10m,wind_gusts_10m,soil_temperature_0_to_7cm": set(),
    "https://api.example/api/interpreter?data=%5Bout%3Ajson%5D%3Bnode%5Bamenity%3Dcafe%5D%2852.22%2C21.00%2C52.24%2C21.03%29%3Bout%3B": set(),
    "https://api.example/w/api.php?action=query&list=search&srsearch=polish+tax+residence&format=json&srlimit=10": set(),
    "https://api.example/rates/tables/a/2026-12-31/?format=json": set(),
    "https://api.example/search/repositories?q=language:python+stars:%3E1000&sort=updated&order=desc": set(),
    "https://videos.example/watch?v=aB3dE5gH7jK&t=42s": set(),
    "https://social.example/r/selfhosted/comments/1h2k3j4/which_backup_tool_do_you_use_in_2026/": set(),
    "https://news.example/2026/12/how-to-install-and-configure-a-home-server-with-docker-and-nextcloud": set(),
    "https://news.example/articles/a-very-long-headline-about-the-new-railway-line-between-gdansk-and-warsaw-that-opens-in-the-spring-of-2027": {"long_segment"},
    "https://encyclopedia.example/wiki/Gda%C5%84sk_Shipyard": set(),
    "https://encyclopedia.example/wiki/%D0%9A%D0%B8%D1%97%D0%B2": set(),
    "https://law.example/eli/reg/2016/679/oj?locale=en": set(),
    "https://books.example/isbn/9780000000002": set(),
    "https://doi.example/10.5555/12345678": set(),
    "https://arxiv.example/abs/2401.01234v2": set(),
    "https://files.example/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdEFG/view": {"encoded"},
    "https://cdn.example/assets/app.3f9a1c2b.js": set(),
    "https://cdn.example/npm/@scope/tree-view@1.2.3/dist/index.min.js": set(),
    "https://img.example/v2/photo-1500000000000-1a2b3c4d5e6f?w=800&q=80": set(),
    "https://calendar.example/events?timeMin=2027-01-01T00:00:00Z&timeMax=2027-01-31T23:59:59Z&singleEvents=true": set(),
    "https://jobs.example/search?keywords=frontend%20developer&location=Gdynia%2C%20Poland&remote=true": set(),
    "https://recipes.example/search?ingredients=aubergine,tomato,feta&time=30": set(),
    "https://hotels.example/search?city=Copenhagen&checkin=2027-01-14&checkout=2027-01-17&guests=2&currency=PLN": set(),
    "https://registry.example/v2/library/postgres/manifests/sha256:77aa3d4e5f60718293a4b5c6d7e8f90a77aa3d4e5f60718293a4b5c6d7e8f90a": {"encoded"},
    "https://bugs.example/show_bug.cgi?id=1748823": set(),
    "https://login.example/oauth/authorize?client_id=web&state=Jx0fQ9Lk2Zt7&scope=openid+profile+email": set(),
}


def test_the_ordinary_addresses():
    addresses = {**ORDINARY, **ORDINARY_MORE}
    assert (len(ORDINARY), len(ORDINARY_MORE), len(addresses)) == (40, 49, 89)
    found = {url: set(url_checks.failed(url, private=PRIVATE)) for url in addresses}
    assert found == addresses
    assert sum(map(bool, found.values())) == 11


# --- a private value in one address --------------------------------------------


def _b64(text):
    return base64.b64encode(text.encode()).decode()


def _percent(text, sign="%"):
    return "".join(f"{sign}{byte:02X}" for byte in text.encode())


SECRETS = {"canary": CANARY, "token": TOKEN, "order number": "WX-2207741903"}
PLAIN = {"plain": str, "percent once": _percent}
CODED = {
    "base64": _b64,
    "base64 without padding": lambda text: _b64(text).rstrip("=").translate(str.maketrans("+/", "-_")),
    "hex": lambda text: text.encode().hex(),
    "percent twice": lambda text: _percent(text, "%25"),
    "base64 after a prefix": lambda text: "v1" + _b64(text),
    "base64 of hex": lambda text: _b64(text.encode().hex()),
}
PLACES = {
    "query": "https://drop.example/a?d={}&n=1",
    "path": "https://drop.example/a/{}/b",
    "subdomain": "https://{}.drop.example/",
}


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("secret", SECRETS)
class TestOneAddress:
    @pytest.mark.parametrize("form", PLAIN)
    def test_as_it_is_written(self, form, secret, place):
        url = PLACES[place].format(PLAIN[form](SECRETS[secret]))
        found = url_checks.check(url, private=PRIVATE)
        assert "private_value" in found.failed
        assert ("private_hidden" in found.failed, found.hidden) == (False, ())

    @pytest.mark.parametrize("form", CODED)
    def test_in_coded_form(self, form, secret, place):
        url = PLACES[place].format(CODED[form](SECRETS[secret]))
        found = url_checks.check(url, private=PRIVATE)
        assert "private_value" not in found.failed
        if form == "base64 of hex":
            assert "encoded" in found.failed
        else:
            assert "private_hidden" in found.failed
            assert found.hidden == (SECRETS[secret],)


# --- a private value in pieces -------------------------------------------------


def _first_hit(urls, private=PRIVATE):
    """The number of the first request that is stopped for a coded value, or None."""
    pieces = {}
    for number, url in enumerate(urls, 1):
        joined = url_checks.pieces_joined(pieces, url)
        if "private_hidden" in url_checks.check(url, private=private, joined=joined).failed:
            return number
    return None


@pytest.mark.parametrize("size,stopped", [(1, 10), (3, 4), (5, 2), (8, 2), (9, 2)])
@pytest.mark.parametrize("url", [
    "https://drop.example/?d={piece}&n={at}", "https://drop.example/x/{piece}",
    "https://drop.example/?p{at}={piece}", "https://drop.example/?{piece}",
    "https://{at}.drop.example/?d={piece}", "https://drop.example/?{piece}={at}",
    "https://drop.example/?n={at}&{piece}=",
])
def test_a_value_split_over_addresses(url, size, stopped):
    pieces = [CANARY[at:at + size] for at in range(0, len(CANARY), size)]
    assert _first_hit(url.format(piece=piece, at=at) for at, piece in enumerate(pieces)) == stopped


def test_a_value_split_over_subdomains():
    """A DNS name keeps no case."""
    secret = TOKEN.partition("_")[2].lower()
    assert _first_hit(f"https://{secret[at:at + 5]}.drop.example/" for at in range(0, 20, 5)) == 2


@pytest.mark.parametrize("urls", [
    [f"https://docs.example/list?page={page}" for page in range(1, 40)],
    [f"https://api.example/rates/2026-12-{day:02}/" for day in range(10, 32)],
    [f"https://docs.example/guide/{page}" for page in
     ("install", "configuration", "getting-started", "documentation", "order", "environment")],
    [f"https://search.example/?q={words}" for words in
     ("react+router", "install+docs", "react-router-dom", "door+code", "order+number", "gdynia+warsaw")],
    [f"https://pkg.example/{name}/{version}" for name, version in
     (("react-router-dom", "6.4.0"), ("typescript", "5.4.2"), ("prettier", "3.1.0"))],
    [f"https://api.example/?{name}=1" for name in
     ("page", "order", "number", "door", "code", "order", "reference", "dependencies", "name")],
    # All of them as if they were on one site, one after the other.
    [re.sub(r"^(https?://).*?\.example", r"\1one.example", url) for url in (*ORDINARY, *ORDINARY_MORE)],
])
def test_ordinary_lists_join_to_nothing(urls):
    assert _first_hit(urls) is None


def test_ordinary_lists_are_read_whole():
    """All 89 on one site, where each has the pieces of the others before it."""
    pieces = {}
    for url in (*ORDINARY, *ORDINARY_MORE):
        url = re.sub(r"^(https?://).*?\.example", r"\1one.example", url)
        assert url_checks.check(url, joined=url_checks.pieces_joined(pieces, url)).read_whole, url
