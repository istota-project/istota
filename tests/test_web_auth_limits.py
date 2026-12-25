"""What bounds an anonymous caller of the sign-in, reset and phone handoff forms."""

# Shared pytest fixtures are intentionally rebound as test parameters.
# ruff: noqa: F811

import asyncio
import sqlite3
import threading
from unittest.mock import MagicMock

import pytest

pytest.importorskip("authlib")
pytest.importorskip("fastapi")

from starlette.requests import Request

from istota import db
from istota.webui import auth as web_auth, mobile_auth
from tests.support import web_sign_in as page
from tests.test_web_auth_routes import (  # noqa: F401 -- fixtures
    PASSWORD, _cheap_password_hash, client, configured, sign_in, signed_in,
)

ORIGIN = {"Origin": "https://example.com"}
CHALLENGE = "YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE"


@pytest.fixture
def verified(configured, monkeypatch):
    configured._config.web.trusted_proxy_hops = 1
    monkeypatch.setattr(configured, "_LOGIN_FAILURE_SECONDS", 0)
    ran = []
    real = web_auth.verify_password
    monkeypatch.setattr(web_auth, "verify_password", lambda *args: ran.append(1) or real(*args))
    return ran


async def test_one_ipv6_network_shares_a_password_budget_and_two_do_not(client, configured, verified):
    configured._config.web.auth_throttle_max_ip = 5
    for n in range(8):
        client.headers["X-Forwarded-For"] = f"2001:db8:1:1::{n + 1:x}"
        await sign_in(client, email=f"a{n}@example.net", password="wrong")
    assert len(verified) == 5
    client.headers["X-Forwarded-For"] = "2001:db8:1:2::1"
    await sign_in(client, email="other@example.net", password="wrong")
    assert len(verified) == 6


async def test_one_ipv6_network_shares_a_phone_request_budget(client, configured):
    configured._config.web.trusted_proxy_hops = 1

    async def ask(address):
        return (await client.post("/istota/auth/mobile/requests", json={"challenge": CHALLENGE, "state": CHALLENGE},
                                  headers={"X-Forwarded-For": address})).status_code

    codes = [await ask(f"2001:db8:1:1::{n + 1:x}") for n in range(mobile_auth.MAX_PENDING + 1)]
    assert codes == [200] * mobile_auth.MAX_PENDING + [429]
    assert await ask("2001:db8:1:2::1") == 200


@pytest.mark.parametrize("host,expected", [
    ("2001:db8:1:1::7", "2001:db8:1:1::/64"), ("192.0.2.1", "192.0.2.1"), ("testclient", "testclient"),
])
def test_a_phone_request_with_no_proxy_is_counted_by_the_connecting_network(configured, host, expected):
    request = Request({"type": "http", "headers": [], "client": (host, 1234)})
    assert configured._handoff_source(request) == expected


@pytest.fixture
def held(configured, monkeypatch):
    """Password work that waits until released, with one slot."""
    release, ran = threading.Event(), []
    monkeypatch.setattr(configured, "_password_slots", asyncio.Semaphore(1))
    monkeypatch.setattr(configured, "_LOGIN_FAILURE_SECONDS", 0)
    held = MagicMock(release=release, ran=ran)

    def work(*args, **kwargs):
        ran.append(1)
        assert release.wait(20)
        return "bad", None

    held.work = work
    yield held
    release.set()


async def _fill(configured, held):
    """The slot and every place in the queue taken."""
    waiting = [asyncio.create_task(configured._run_password_work(held.work))
               for _ in range(configured._PASSWORD_QUEUE_MAX + 1)]
    for _ in range(3):
        await asyncio.sleep(0)
    assert configured._password_waiting == configured._PASSWORD_QUEUE_MAX
    return waiting


async def test_a_sign_in_past_the_queue_fails_as_a_wrong_password_and_costs_no_attempt(
    client, configured, held, monkeypatch,
):
    wrong = await sign_in(client, password="wrong")
    token = await page.csrf(client)
    authenticate = MagicMock(side_effect=AssertionError("the queue was full"))
    before = [list(times) for times in configured._login_ingress.values()]
    waiting = await _fill(configured, held)
    with monkeypatch.context() as patch:
        patch.setattr(web_auth, "authenticate", authenticate)
        refused = await page.post(client, page.SIGN_IN, {"email": "alice@example.com", "password": PASSWORD}, token)
    assert (refused.status_code, refused.content) == (wrong.status_code, wrong.content)
    authenticate.assert_not_called()
    assert [list(times) for times in configured._login_ingress.values() if times] == before
    held.release.set()
    await asyncio.gather(*waiting)
    assert len(held.ran) == configured._PASSWORD_QUEUE_MAX + 1
    assert configured._password_waiting == 0
    assert signed_in(await sign_in(client))


async def test_a_password_link_past_the_queue_stays_live(client, configured, held):
    token = web_auth.issue_token(configured._config.db_path, "alice", "reset", 3600)
    csrf = await page.csrf(client, "set-password")
    body = {"token": token, "password": PASSWORD, "confirm_password": PASSWORD}
    waiting = await _fill(configured, held)
    refused = await page.post(client, page.SET_PASSWORD, body, csrf)
    assert refused.status_code == 503 and refused.json()["state"] == "unavailable"
    held.release.set()
    await asyncio.gather(*waiting)
    assert (await page.post(client, page.SET_PASSWORD, body, csrf)).json()["state"] == "redirect"


async def test_a_password_change_past_the_queue_changes_nothing_and_costs_no_attempt(client, configured, held):
    assert signed_in(await sign_in(client))
    before = [list(times) for times in configured._login_ingress.values()]
    waiting = await _fill(configured, held)
    refused = await client.post("/istota/api/account/password", headers=ORIGIN,
                                json={"current_password": PASSWORD, "new_password": "another long passphrase"})
    assert refused.status_code == 400 and "not accepted" in refused.json()["detail"]
    assert [list(times) for times in configured._login_ingress.values() if times] == before
    held.release.set()
    await asyncio.gather(*waiting)
    assert signed_in(await sign_in(client))


async def test_a_step_up_past_the_queue_keeps_its_proof_and_costs_no_attempt(client, configured, held):
    assert signed_in(await sign_in(client))
    proof = await page.step_up(client, "admin_identity_change", PASSWORD)
    before = [list(times) for times in configured._login_ingress.values()]
    waiting = await _fill(configured, held)
    url = "/istota/api/admin/users/alice/identity"
    body = {"email": "alice@example.com", "step_up": proof}
    refused = await client.put(url, json=body, headers=ORIGIN)
    assert refused.status_code == 403 and refused.json()["reason"] == "throttled"
    assert [list(times) for times in configured._login_ingress.values() if times] == before
    held.release.set()
    await asyncio.gather(*waiting)
    assert (await client.put(url, json=body, headers=ORIGIN)).status_code == 200


async def test_a_waiter_that_gives_up_leaves_the_queue(configured, held):
    waiting = await _fill(configured, held)
    waiting[-1].cancel()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert configured._password_waiting == configured._PASSWORD_QUEUE_MAX - 1
    held.release.set()
    await asyncio.gather(*waiting, return_exceptions=True)
    assert configured._password_waiting == 0


@pytest.fixture
def looked_up(configured, monkeypatch):
    configured._config.web.trusted_proxy_hops = 1
    calls = []
    real = web_auth.issue_mail_link_if_allowed
    monkeypatch.setattr(web_auth, "issue_mail_link_if_allowed", lambda *args, **kw: calls.append(args[2]) or real(*args, **kw))
    return calls


async def test_reset_requests_from_one_address_stop_at_its_budget_and_answer_the_same(client, configured, looked_up):
    client.headers["X-Forwarded-For"] = "203.0.113.9"
    csrf = await page.csrf(client, "reset")
    answers = [await page.post(client, page.RESET, {"email": f"x{n}@example.net"}, csrf) for n in range(40)]
    assert {(answer.status_code, answer.content) for answer in answers} == {(200, answers[0].content)}
    assert len(looked_up) == configured._config.web.auth_throttle_max_ip == 30


async def test_wrong_passwords_do_not_spend_the_reset_budget(client, configured, looked_up, monkeypatch):
    monkeypatch.setattr(configured, "_LOGIN_FAILURE_SECONDS", 0)
    for _ in range(configured._config.web.auth_throttle_max_email + 1):
        await sign_in(client, password="wrong")
    assert (await page.request_reset(client, "alice@example.com")).json()["state"] == "sent"
    assert looked_up == ["alice@example.com"]


@pytest.mark.parametrize("route", ["request", "pair"])
def test_a_throttled_handoff_is_refused_without_the_write_lock(configured, route):
    config = configured._config
    kind, attempts = {"request": ("mobile_create", mobile_auth.MAX_CREATIONS),
                      "pair": ("mobile_pair", mobile_auth.MAX_PAIR_ATTEMPTS)}[route]
    source = "192.0.2.1"
    with db.get_db(config.db_path) as conn:
        conn.executemany("INSERT INTO web_auth_attempts(kind,key,at) VALUES(?,?,?)",
                         [(kind, mobile_auth._source_digest(source), web_auth._timestamp())] * attempts)

    def ask(address):
        if route == "request":
            return mobile_auth.create_request(config.db_path, challenge=CHALLENGE, state=CHALLENGE, source=address)
        return mobile_auth.redeem_pairing(config, pairing=CHALLENGE, challenge=CHALLENGE, state=CHALLENGE,
                                          source=address)

    outcome = []

    def refused():
        try:
            ask(source)
        except Exception as exc:
            outcome.append(exc)

    holder = sqlite3.connect(config.db_path, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        thread = threading.Thread(target=refused)
        thread.start()
        thread.join(10)
        waited = thread.is_alive()
    finally:
        holder.execute("ROLLBACK")
        holder.close()
        thread.join()
    assert not waited, "the refusal waited for the write lock"
    assert isinstance(outcome[0], mobile_auth.HandoffError) and str(outcome[0]) == "throttled"


def test_expired_requests_at_the_cap_are_pruned_rather_than_refused(configured, monkeypatch):
    monkeypatch.setattr(mobile_auth, "MAX_REQUESTS", 3)
    path = configured._config.db_path
    for n in range(3):
        mobile_auth.create_request(path, challenge=CHALLENGE, state=CHALLENGE, source=f"192.0.2.{n}")
    with db.get_db(path) as conn:
        conn.execute("UPDATE web_mobile_auth_requests SET expires_at=?", (web_auth._timestamp(-1),))
    assert mobile_auth.create_request(path, challenge=CHALLENGE, state=CHALLENGE, source="192.0.2.9").request_id
