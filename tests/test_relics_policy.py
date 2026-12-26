"""The headers that confine a relic, and which requests may have its HTML.

What a browser does with them is measured by `tests/support/relic_probe`; these
hold the values the measurement was made with.
"""

import pytest
from starlette.datastructures import Headers

from istota.relics import policy

ORIGIN = "https://istota.example.com"
PATH = "/istota/relics/a1B2c3D4e5F6g7H8/document"
FRAMED = {"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-origin"}


def _directives(headers):
    pairs = (part.strip().partition(" ") for part in headers["Content-Security-Policy"].split(";"))
    return {name: value for name, _, value in pairs}


def test_document_headers_are_exact():
    headers = policy.document_headers()
    assert _directives(headers) == {
        "sandbox": "allow-scripts allow-modals",
        "default-src": "'none'",
        "script-src": "'unsafe-inline' 'wasm-unsafe-eval' blob:",
        "style-src": "'unsafe-inline'",
        "img-src": "data: blob:",
        "media-src": "data: blob:",
        "font-src": "data:",
        "connect-src": "data: blob:",
        "worker-src": "blob:",
        "frame-src": "'none'",
        "object-src": "'none'",
        "form-action": "'none'",
        "base-uri": "'none'",
        "frame-ancestors": "'self'",
        "webrtc": "'block'",
    }
    assert {name: value for name, value in headers.items() if name != "Content-Security-Policy"} == {
        "Connection-Allowlist": "()",
        "X-DNS-Prefetch-Control": "off",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }


def test_viewer_headers_are_exact():
    headers = policy.viewer_headers(ORIGIN, PATH)
    assert _directives(headers) == {
        "default-src": "'none'",
        "script-src": "'self'",
        "style-src": "'self'",
        "img-src": "'self'",
        "connect-src": "'self'",
        "manifest-src": "'self'",
        "frame-src": ORIGIN + PATH,
        "base-uri": "'none'",
        "form-action": "'none'",
        "frame-ancestors": "'none'",
    }
    assert {name: value for name, value in headers.items() if name != "Content-Security-Policy"} == {
        "Cross-Origin-Opener-Policy": "same-origin",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }


def test_a_page_with_only_a_message_may_frame_nothing():
    framed, plain = policy.viewer_headers(ORIGIN, PATH), policy.message_headers()
    directives = _directives(framed)
    del directives["frame-src"]
    assert directives == _directives(plain)
    assert {**framed, "Content-Security-Policy": ""} == {**plain, "Content-Security-Policy": ""}


def test_the_frame_never_gets_its_origin_back():
    values = [policy.FRAME_SANDBOX, *policy.document_headers().values(),
              *policy.viewer_headers(ORIGIN, PATH).values(), *policy.message_headers().values()]
    assert not [value for value in values if "allow-same-origin" in value]
    # The attribute and the header are one value, so neither can be loosened alone.
    assert f"sandbox {policy.FRAME_SANDBOX};" in policy.document_headers()["Content-Security-Policy"]


@pytest.mark.parametrize("origin", ["https://a.example/", "https://a.example *", "https://a.example;", "javascript:", "", "*"])
def test_an_origin_cannot_add_to_the_policy(origin):
    with pytest.raises(ValueError):
        policy.viewer_headers(origin, PATH)


@pytest.mark.parametrize("path", ["", "/", "/a/", "/a b", "/a;b", "/a,b", "/a\n", "a", "/a?b", "/a/../b"])
def test_a_path_cannot_add_to_the_policy_or_widen_it(path):
    with pytest.raises(ValueError):
        policy.viewer_headers(ORIGIN, path)


def test_the_viewers_frame_gets_the_document():
    assert policy.document_request_refusal(FRAMED) is None
    assert policy.document_request_refusal({name.lower(): value for name, value in FRAMED.items()}) is None


@pytest.mark.parametrize(("changed", "reason"), [
    ({"Sec-Fetch-Dest": None}, "no_fetch_metadata"),
    ({"Sec-Fetch-Site": None}, "no_fetch_metadata"),
    ({"Sec-Fetch-Dest": "document"}, "not_a_frame"),
    ({"Sec-Fetch-Dest": "empty"}, "not_a_frame"),
    ({"Sec-Fetch-Dest": "embed"}, "not_a_frame"),
    ({"Sec-Fetch-Dest": ""}, "not_a_frame"),
    ({"Sec-Fetch-Site": "cross-site"}, "not_same_origin"),
    ({"Sec-Fetch-Site": "same-site"}, "not_same_origin"),
    ({"Sec-Fetch-Site": "none"}, "not_same_origin"),
])
def test_any_other_request_for_the_document_is_refused(changed, reason):
    headers = {name: value for name, value in {**FRAMED, **changed}.items() if value is not None}
    assert policy.document_request_refusal(headers) == reason


@pytest.mark.parametrize("order", [("document", "iframe"), ("iframe", "document"), ("iframe", "iframe")])
def test_a_header_sent_twice_is_refused(order):
    raw = [(b"sec-fetch-dest", value.encode()) for value in order] + [(b"sec-fetch-site", b"same-origin")]
    assert policy.document_request_refusal(Headers(raw=raw)) == "not_a_frame"
