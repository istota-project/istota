"""`email watch` never makes Istota's own auth mail a job's trigger, and moves on.

The messages and their shapes are `test_auth_mail_reads`'s; the mailboxes are
`test_mail_watch`'s.
"""

from __future__ import annotations

import pytest
from imap_tools import MailMessage

from tests.test_auth_mail_reads import (
    _auth_message, _carries_secret, _fetched, _gmail_json, _ordinary, _raw_ids, _with_id,
)
from tests.test_mail_watch import (  # noqa: F401 — fixtures
    _gmail_watch, _imap_watch, _record, _set_cursor, channel, gmail, imap, store,
)


@pytest.fixture
def auth(store):  # noqa: F811
    """An auth mail a relay sent on under its own address and id: the bot's own
    address is never a trigger, so it would be passed over for that alone."""
    message = _auth_message(store["config"])
    message.replace_header("From", "noreply@relay.example")
    return _with_id(message, "<relay-1@relay.example>")


def test_imap_passes_over_it_and_moves_on(store, imap, auth, capsys):  # noqa: F811
    _set_cursor(store, "work", "9:51")
    imap["add"](_fetched(51, auth))
    code, out = _imap_watch(capsys)
    assert code == 1 and out["status"] == "none" and out["cursor"] == "9:52", out


def test_imap_reports_an_ordinary_mail_that_quotes_a_code(store, imap, auth, capsys):  # noqa: F811
    _set_cursor(store, "work", "9:51")
    imap["add"](_fetched(51, auth), _fetched(52, _ordinary()))
    code, out = _imap_watch(capsys)
    assert code == 0 and out["trigger"]["uid"] == 52 and _carries_secret(out["message"])


def test_imap_passes_over_one_whose_body_will_not_parse(store, imap, auth, capsys):  # noqa: F811
    """The stand-in for such a message shows its subject."""
    _set_cursor(store, "work", "9:51")
    imap["add"](_fetched(51, auth))
    imap["state"]["unparsed"]["full"].add(51)
    code, out = _imap_watch(capsys)
    assert code == 1 and out["cursor"] == "9:52" and not _carries_secret(out), out


def test_imap_reports_a_mail_with_an_odd_id_header(store, imap, capsys):  # noqa: F811
    _set_cursor(store, "work", "9:51")
    imap["add"](MailMessage([(b"51 (UID 51 FLAGS () BODY[] {1}", _raw_ids()), b")"]))
    code, out = _imap_watch(capsys)
    assert code == 0 and out["trigger"]["uid"] == 51, out


def test_gmail_passes_over_it_and_moves_on(store, gmail, auth, capsys):  # noqa: F811
    gmail["add"](_gmail_json("18c7", auth), _gmail_json("18c8", _ordinary()))
    gmail["state"]["pages"] = [{"history": [_record("101", "18c7")]}]
    _set_cursor(store, "gmail", "100")
    code, out = _gmail_watch(capsys)
    assert code == 1 and out["status"] == "none" and out["cursor"] == "500", out
    gmail["state"]["pages"] = [{"history": [_record("101", "18c7"), _record("102", "18c8")]}]
    code, out = _gmail_watch(capsys)
    assert code == 0 and out["trigger"]["message_id"] == "18c8", out
