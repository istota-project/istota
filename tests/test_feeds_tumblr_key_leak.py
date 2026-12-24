"""The Tumblr API key never leaves the provider in an error (ISSUE-1023).

The key rides in the query string, and `requests` puts the full URL in the
text of an HTTPError and of a connection error built on urllib3's
MaxRetryError. `poll_feed` logs that text and stores it in `feeds.last_error`,
which the model's `feeds list` and the web page read.
"""

import inspect
import logging

import pytest
import requests

from istota.feeds import db as feeds_db
from istota.feeds import poller
from istota.feeds.models import FeedRecord

KEY = "SEKRIT-KEY-123"


class _Resp:
    headers = {}

    def __init__(self, url, status_code):
        self.url = url
        self.status_code = status_code

    def raise_for_status(self):
        r = requests.Response()
        r.status_code = self.status_code
        r.reason = "Not Found"
        r.url = self.url
        r.raise_for_status()

    def json(self):
        return {"response": {"posts": []}}


def _record(url, source_type):
    fields = inspect.signature(FeedRecord).parameters
    kw = {k: None for k, p in fields.items() if p.default is inspect._empty}
    kw.update(id=1, url=url, source_type=source_type)
    return FeedRecord(**kw)


def _full_url(url, params):
    return requests.Request("GET", url, params=params).prepare().url


def test_tumblr_404_keeps_the_key_out_of_the_error_and_the_log(monkeypatch, caplog):
    def fake_get(self, url, params=None, timeout=None):
        return _Resp(_full_url(url, params), 404)

    monkeypatch.setattr("istota.feeds.providers.tumblr.requests.Session.get", fake_get)
    with caplog.at_level(logging.DEBUG):
        result = poller.poll_feed(_record("https://goneblog.tumblr.com", "tumblr"), tumblr_api_key=KEY)
    assert result.error and KEY not in result.error
    assert "404" in result.error
    assert KEY not in caplog.text
    assert result.host_answered and not result.unreachable


@pytest.mark.parametrize("exc_type, unreachable", [
    (requests.ConnectionError, True),
    (requests.ConnectTimeout, True),
    (requests.ReadTimeout, True),
    (requests.TooManyRedirects, False),
])
def test_tumblr_request_errors_keep_the_key_out(monkeypatch, caplog, exc_type, unreachable):
    def fake_get(self, url, params=None, timeout=None):
        raise exc_type(f"Max retries exceeded with url: {_full_url(url, params)}")

    monkeypatch.setattr("istota.feeds.providers.tumblr.requests.Session.get", fake_get)
    with caplog.at_level(logging.DEBUG):
        result = poller.poll_feed(_record("https://someblog.tumblr.com", "tumblr"), tumblr_api_key=KEY)
    assert result.error and KEY not in result.error
    assert KEY not in caplog.text
    assert result.unreachable is unreachable


def test_tumblr_unreadable_body_keeps_the_key_out(monkeypatch):
    class _BadJson(_Resp):
        def json(self):
            raise requests.JSONDecodeError(f"bad body from {self.url}", "", 0)

    def fake_get(self, url, params=None, timeout=None):
        return _BadJson(_full_url(url, params), 200)

    monkeypatch.setattr("istota.feeds.providers.tumblr.requests.Session.get", fake_get)
    result = poller.poll_feed(_record("https://someblog.tumblr.com", "tumblr"), tumblr_api_key=KEY)
    assert result.error and KEY not in result.error


@pytest.mark.parametrize("url, secret", [
    ("https://reader:hunter2pass@example.com/private.xml", "hunter2pass"),
    ("https://example.com/private.xml?token=feedtoken123", "feedtoken123"),
])
def test_rss_failure_log_does_not_print_the_feeds_credential(caplog, url, secret):
    def broken(url, *, headers):
        raise RuntimeError("boom")

    with caplog.at_level(logging.DEBUG):
        result = poller.poll_feed(_record(url, "rss"), http_get=broken)
    assert result.error == "boom"
    assert secret not in caplog.text
    assert "example.com/private.xml" in caplog.text


def test_v11_migration_clears_a_stored_tumblr_key(tmp_path):
    path = tmp_path / "feeds.db"
    feeds_db.init_db(path)
    leaked = f"404 Client Error: Not Found for url: https://api.tumblr.com/v2/blog/x/posts?api_key={KEY}&limit=50"
    with feeds_db.connect(path) as conn:
        ids = {}
        for name, url, source, error in (
            ("leaked", "https://goneblog.tumblr.com", "tumblr", leaked),
            ("tumblr_other", "https://other.tumblr.com", "tumblr", "tumblr payload has no `response` object"),
            ("rss", "https://example.com/feed.xml", "rss", "The feed took too long to answer."),
        ):
            ids[name] = feeds_db.upsert_feed(
                conn, url=url, title=None, site_url=None, source_type=source,
                category_id=None, poll_interval_minutes=30,
            )
            conn.execute("UPDATE feeds SET last_error = ?, error_count = 3 WHERE id = ?", (error, ids[name]))
        conn.execute("UPDATE schema_meta SET value='10' WHERE key='version'")
        conn.commit()

    feeds_db.init_db(path)

    with feeds_db.connect(path) as conn:
        rows = {
            r["id"]: r for r in conn.execute("SELECT id, last_error, error_count FROM feeds")
        }
        version = conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()["value"]
    assert KEY not in (rows[ids["leaked"]]["last_error"] or "")
    assert rows[ids["leaked"]]["error_count"] == 3
    assert rows[ids["tumblr_other"]]["last_error"] == "tumblr payload has no `response` object"
    assert rows[ids["rss"]]["last_error"] == "The feed took too long to answer."
    assert version == str(feeds_db.SCHEMA_VERSION)
