"""An admin's decision on a host a user's chats asked for: the grant, the request row
and the notifications change together, and a second decision changes nothing.

The notifications' own text and views are in `tests/test_notification_resolvers.py`.
"""

from __future__ import annotations

import logging

import pytest

from istota import db, user_profiles
from istota.config import Config, UserConfig
from istota.rooms import egress, network_decisions, network_requests
from istota.rooms.network_decisions import AlreadyDecided

USER = "alice"
HOST = "api.example.com"
NOTE = "canary-note for the tasks"


@pytest.fixture
def config(tmp_path):
    cfg = Config(
        db_path=tmp_path / "istota.db",
        admin_users={"carol", "root"},
        users={"alice": UserConfig(display_name="Alice"), "carol": UserConfig(display_name="Carol")},
    )
    db.init_db(cfg.db_path)
    for user in (USER, "bob", "carol", "root"):
        user_profiles.ensure_profile(cfg.db_path, user)
    return cfg


@pytest.fixture
def conn(config):
    with db.get_db(config.db_path) as c:
        yield c


def _request(conn, config, host=HOST, *, user=USER) -> int:
    row, _new = network_requests.create(conn, config, user, host, "canary-reason", via="web")
    conn.commit()
    return row["id"]


def _granted(conn, user=USER):
    return egress.approved_hosts(conn, user, egress.CHAT_SUBJECT)


def _notices(conn, source, state="open"):
    return [
        (row["user_id"], row["dedup_key"]) for row in conn.execute(
            "SELECT user_id, dedup_key FROM notifications WHERE source = ? AND state = ? "
            "ORDER BY user_id, id", (source, state),
        )
    ]


def _admins_asked(conn):
    return [user for user, _key in _notices(conn, "network_request")]


class TestDecide:
    def test_approving_grants_records_and_tells(self, conn, config):
        request_id = _request(conn, config)
        assert _admins_asked(conn) == ["carol", "root"]

        row = network_decisions.approve(conn, config, request_id, admin_id="carol", note=f" {NOTE}\n")

        assert row == network_requests.get(conn, request_id)
        assert (row["status"], row["decided_by"], row["note"]) == ("approved", "carol", NOTE)
        assert row["decided_at"].endswith("Z")
        assert _granted(conn) == {HOST}
        assert _granted(conn, "bob") == frozenset()
        assert _admins_asked(conn) == []
        assert _notices(conn, "network_request", "resolved") == [
            ("carol", f"request:{request_id}"), ("root", f"request:{request_id}")]
        assert _notices(conn, "network_request_answer") == [(USER, f"request:{request_id}:approved")]

    def test_denying_grants_nothing(self, conn, config):
        request_id = _request(conn, config)
        row = network_decisions.deny(conn, config, request_id, admin_id="root", note=NOTE)
        assert (row["status"], row["decided_by"], row["note"]) == ("denied", "root", NOTE)
        assert _granted(conn) == frozenset()
        assert _admins_asked(conn) == []
        assert _notices(conn, "network_request_answer") == [(USER, f"request:{request_id}:denied")]

    def test_one_transaction_holds_the_whole_decision(self, conn, config):
        request_id = _request(conn, config)
        network_decisions.approve(conn, config, request_id, admin_id="carol")
        assert conn.in_transaction
        conn.rollback()
        assert network_requests.get(conn, request_id)["status"] == "pending"
        assert _granted(conn) == frozenset()
        assert _admins_asked(conn) == ["carol", "root"]
        assert _notices(conn, "network_request_answer") == []

    @pytest.mark.parametrize("first", ["approve", "deny"])
    @pytest.mark.parametrize("second", ["approve", "deny"])
    def test_the_first_decision_stands(self, conn, config, first, second):
        request_id = _request(conn, config)
        decided = getattr(network_decisions, first)(conn, config, request_id, admin_id="carol")
        granted = _granted(conn)
        with pytest.raises(AlreadyDecided):
            getattr(network_decisions, second)(conn, config, request_id, admin_id="root")
        assert network_requests.get(conn, request_id) == decided
        assert _granted(conn) == granted
        assert len(_notices(conn, "network_request_answer")) == 1

    @pytest.mark.parametrize("decide", ["approve", "deny"])
    def test_a_withdrawn_request_and_one_that_never_was(self, conn, config, decide):
        request_id = _request(conn, config)
        network_requests.withdraw(conn, USER, request_id)
        with pytest.raises(AlreadyDecided):
            getattr(network_decisions, decide)(conn, config, request_id, admin_id="carol")
        with pytest.raises(LookupError):
            getattr(network_decisions, decide)(conn, config, 9999, admin_id="carol")
        assert not issubclass(AlreadyDecided, LookupError)
        assert _granted(conn) == frozenset()

    def test_a_grant_that_is_refused_writes_nothing(self, conn, config):
        request_id = _request(conn, config)
        conn.execute("UPDATE network_requests SET host = '192.0.2.4' WHERE id = ?", (request_id,))
        conn.commit()
        with pytest.raises(egress.EntryRefused):
            network_decisions.approve(conn, config, request_id, admin_id="carol")
        # What a caller that caught the refusal and committed would keep.
        conn.commit()
        row = network_requests.get(conn, request_id)
        assert (row["status"], row["decided_by"]) == ("pending", None)
        assert conn.execute("SELECT count(*) FROM egress_grants").fetchone()[0] == 0
        assert _admins_asked(conn) == ["carol", "root"]
        assert _notices(conn, "network_request_answer") == []

    def test_a_site_an_admin_blocked_has_to_be_unblocked_first(self, conn, config):
        """A block settles what waits, so this is one that came in beside it."""
        request_id = _request(conn, config)
        conn.execute(
            "INSERT INTO site_rules (host, user_id, rule, set_by, set_at) "
            "VALUES ('example.com', ?, 'block', 'root', '2027-01-01T00:00:00Z')", (USER,))
        conn.commit()
        with pytest.raises(network_requests.RequestRefused) as refused:
            network_decisions.approve(conn, config, request_id, admin_id="carol")
        assert refused.value.reason == "blocked_site"
        assert str(refused.value) == "Blocked by example.com. Remove that block first."
        conn.commit()
        assert network_requests.get(conn, request_id)["status"] == "pending"
        assert _granted(conn) == frozenset()
        network_decisions.deny(conn, config, request_id, admin_id="carol")

    def test_a_long_note_is_cut(self, conn, config):
        row = network_decisions.deny(
            conn, config, _request(conn, config), admin_id="carol", note="n" * 5000)
        assert row["note"] == "n" * network_decisions.MAX_NOTE_CHARS

    def test_an_admin_may_decide_their_own(self, conn, config):
        request_id = _request(conn, config, user="carol")
        network_decisions.approve(conn, config, request_id, admin_id="carol")
        assert _granted(conn, "carol") == {HOST}


class TestRevoke:
    def _approved(self, conn, config, **kwargs):
        request_id = _request(conn, config, **kwargs)
        network_decisions.approve(conn, config, request_id, admin_id="carol")
        conn.commit()
        return request_id

    def test_an_admin_takes_one_off_and_the_user_is_told(self, conn, config):
        request_id = self._approved(conn, config)
        theirs = self._approved(conn, config, user="bob")

        assert network_decisions.revoke(conn, config, USER, "API.example.com:443", by="root") is True

        assert _granted(conn) == frozenset()
        row = network_requests.get(conn, request_id)
        assert (row["status"], row["decided_by"]) == ("revoked", "root")
        # The news that it was approved is no longer true.
        assert _notices(conn, "network_request_answer") == [
            (USER, f"request:{request_id}:revoked"), ("bob", f"request:{theirs}:approved")]
        assert _granted(conn, "bob") == {HOST}
        assert network_requests.get(conn, theirs)["status"] == "approved"

    def test_the_user_takes_their_own_off_and_is_told_nothing(self, conn, config):
        request_id = self._approved(conn, config)
        assert network_decisions.revoke(conn, config, USER, HOST, by=USER) is True
        assert _granted(conn) == frozenset()
        assert network_requests.get(conn, request_id)["status"] == "revoked"
        assert _notices(conn, "network_request_answer") == []

    def test_only_the_newest_approval_is_marked(self, conn, config):
        first = self._approved(conn, config)
        egress.remove_chat_host(conn, USER, HOST)
        second = self._approved(conn, config)
        network_decisions.revoke(conn, config, USER, HOST, by="root")
        assert network_requests.get(conn, first)["status"] == "approved"
        assert network_requests.get(conn, second)["status"] == "revoked"

    def test_nothing_to_take_off(self, conn, config):
        self._approved(conn, config, user="bob")
        for host in (HOST, "other.example.com", "", "https://nowhere"):
            assert network_decisions.revoke(conn, config, USER, host, by="root") is False
        assert _notices(conn, "network_request_answer") == [("bob", "request:1:approved")]

    def test_a_grant_nobody_asked_for_can_go_and_the_user_is_told(self, conn, config):
        egress.approve_chat_host(conn, USER, HOST)
        assert network_decisions.revoke(conn, config, USER, HOST, by="root") is True
        [(user, key)] = _notices(conn, "network_request_answer")
        assert user == USER and HOST not in key


def test_the_grants_name_who_approved_them(conn, config):
    network_decisions.approve(conn, config, _request(conn, config), admin_id="carol", note=NOTE)
    network_decisions.deny(conn, config, _request(conn, config, "no.example.com"), admin_id="carol")
    egress.approve_chat_host(conn, "bob", HOST)  # with no request of his
    conn.execute(
        "INSERT INTO egress_grants (user_id, subject, entry, decided_via) "
        "VALUES (?, 'cron:digest', 'job.example.com', 'web')", (USER,),
    )
    mine, bobs = network_decisions.list_grants(conn)
    assert mine.pop("decided_at").endswith("Z")
    assert mine == {
        "user_id": USER, "host": HOST, "decided_by": "carol", "reason": "canary-reason",
        "note": NOTE}
    assert bobs == {
        "user_id": "bob", "host": HOST, "decided_by": None, "decided_at": None, "reason": None,
        "note": None}


def test_the_log_names_the_request_and_never_the_words(conn, config, caplog):
    with caplog.at_level(logging.DEBUG):
        first = _request(conn, config)
        network_decisions.approve(conn, config, first, admin_id="carol", note=NOTE)
        network_decisions.revoke(conn, config, USER, HOST, by="root")
        second = _request(conn, config)
        network_decisions.deny(conn, config, second, admin_id="root", note=NOTE)
    text = caplog.text
    assert f"network_request_approved user={USER} admin=carol request={first}" in text
    assert f"network_grant_revoked user={USER} by=root request={first}" in text
    assert f"network_request_denied user={USER} admin=root request={second}" in text
    assert HOST not in text and "canary" not in text
