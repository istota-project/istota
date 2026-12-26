"""The relic's document and its saved data, for a signed-in owner, on the real app."""

from unittest.mock import AsyncMock

import pytest

from tests.test_web_app import _make_config, _needs_web_deps, _patch_app

pytestmark = _needs_web_deps

try:
    from httpx import ASGITransport, AsyncClient
except ImportError:  # pragma: no cover - covered by _needs_web_deps
    pass

from istota.config import UserConfig, WebConfig
from istota.relics import policy, store

ORIGIN = {"origin": "https://example.com"}
FRAMED = {"sec-fetch-dest": "iframe", "sec-fetch-site": "same-origin"}
PAGE = "<!doctype html><h1>Słowa</h1>"
UNKNOWN = "0123456789abcdef"


@pytest.fixture
def config(tmp_path):
    cfg = _make_config(tmp_path, users={
        "alice": UserConfig(display_name="Alice"), "bob": UserConfig(display_name="Bob"),
    })
    cfg.admin_users = {"bob"}
    return cfg


@pytest.fixture
def relic(config):
    return store.save(config.db_path, "alice", slug="words", title="Words", source_path="words.html",
                      content=PAGE.encode(), max_per_user=50)


@pytest.fixture
async def client(config):
    async with AsyncClient(transport=ASGITransport(app=_patch_app(config)), base_url="https://example.com") as c:
        yield c


async def _login(client, user_id="alice"):
    import istota.webui.app as mod

    mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": user_id})
    response = await client.get("/istota/callback", follow_redirects=False)
    client.cookies.clear()
    return response.cookies


def _url(relic_id, what):
    return f"/istota/relics/{relic_id}/{what}"


async def _document(client, relic_id, cookies=None, headers=FRAMED):
    client.cookies.clear()
    return await client.get(_url(relic_id, "document"), cookies=cookies, headers=headers, follow_redirects=False)


async def _put(client, relic_id, body, cookies=None, headers=ORIGIN):
    client.cookies.clear()
    kind = {"content": body} if isinstance(body, bytes) else {"json": body}
    return await client.put(_url(relic_id, "data"), cookies=cookies, headers=headers, **kind)


# --- the document ------------------------------------------------------------


async def test_the_owner_gets_the_page_with_the_saved_data_in_front(client, config, relic):
    store.merge_data(config.db_path, "alice", relic.id, store.DataChange(set={"word": "</script>kot"}))
    answer = await _document(client, relic.id, await _login(client))
    assert answer.status_code == 200
    assert answer.headers["content-type"] == "text/html; charset=utf-8"
    assert answer.text.startswith("<!doctype html><script>(function")
    assert answer.text.endswith("</script><h1>Słowa</h1>")
    assert "\\u003c/script\\u003ekot" in answer.text
    for name, value in policy.document_headers().items():
        assert answer.headers.get_list(name) == [value], name


async def test_every_refusal_of_access_reads_the_same(client, config, relic):
    alice, bob = await _login(client), await _login(client, "bob")
    refused = {
        "nobody": await _document(client, relic.id),
        "another user, an admin": await _document(client, relic.id, bob),
        "an unknown id": await _document(client, UNKNOWN, alice),
        "an unknown id, nobody": await _document(client, UNKNOWN),
        "not an id": await _document(client, "words", alice),
        "opened by its address": await _document(
            client, relic.id, alice, {"sec-fetch-dest": "document", "sec-fetch-site": "none"}),
        "no fetch metadata": await _document(client, relic.id, alice, {}),
        "framed by another site": await _document(
            client, relic.id, alice, {**FRAMED, "sec-fetch-site": "cross-site"}),
    }
    store.delete_files(config.db_path, relic.id)
    refused["the file is missing"] = await _document(client, relic.id, alice)
    config.relics.enabled = False
    refused["switched off"] = await _document(client, relic.id, alice)

    def seen(answer):
        headers = {k: v for k, v in answer.headers.items() if k not in ("set-cookie", "vary")}
        return answer.status_code, headers, answer.content

    assert {seen(a)[0] for a in refused.values()} == {404}
    first = seen(refused["nobody"])
    assert {who: seen(a) for who, a in refused.items() if seen(a) != first} == {}
    assert first[1]["content-security-policy"] == policy.document_headers()["Content-Security-Policy"]
    assert "location" not in first[1]


async def test_the_page_is_not_served_after_signing_out_everywhere(client, config, relic):
    from istota.webui import auth

    cookies = await _login(client)
    assert (await _document(client, relic.id, cookies)).status_code == 200
    from istota import db

    with db.get_db(config.db_path) as conn:
        auth.retire_sessions_in(conn, "alice")
    assert (await _document(client, relic.id, cookies)).status_code == 404


async def test_without_sign_in_the_one_local_user_is_the_owner(client, config, relic):
    config.users.pop("bob")
    config.web = WebConfig(enabled=True, auth=["none"], port=8766)
    client.base_url = "http://127.0.0.1:8766"
    assert (await _document(client, relic.id)).status_code == 200
    assert (await _document(client, UNKNOWN)).status_code == 404


# --- the saved data ----------------------------------------------------------


async def test_a_change_is_merged_by_key(client, config, relic):
    cookies = await _login(client)
    first = await _put(client, relic.id, {"set": {"a": "1", "b": "2"}}, cookies)
    assert (first.status_code, first.content) == (204, b"")
    assert first.headers["cache-control"] == "private, no-store"
    assert (await _put(client, relic.id, {"set": {"c": "3"}, "remove": ["a"]}, cookies)).status_code == 204
    assert store.read_data(config.db_path, "alice", relic.id) == {"b": "2", "c": "3"}
    assert (await _put(client, relic.id, {"clear": True, "set": {"d": "4"}}, cookies)).status_code == 204
    assert store.read_data(config.db_path, "alice", relic.id) == {"d": "4"}


async def test_nobody_else_can_write_and_each_reads_the_same(client, config, relic):
    alice, bob = await _login(client), await _login(client, "bob")
    change = {"set": {"a": "1"}}
    answers = [
        await _put(client, relic.id, change),
        await _put(client, relic.id, change, bob),
        await _put(client, UNKNOWN, change, alice),
        await _put(client, "words", change, alice),
        # Refused before the body is looked at.
        await _put(client, relic.id, b"not json", bob),
    ]
    config.relics.enabled = False
    answers.append(await _put(client, relic.id, change, alice))
    assert {(a.status_code, a.content) for a in answers} == {(401, answers[0].content)}
    assert store.read_data(config.db_path, "alice", relic.id) == {}


@pytest.mark.parametrize("headers", [{}, {"origin": "null"}, {"origin": "https://evil.example"}])
async def test_a_write_from_another_origin_is_refused(client, config, relic, headers):
    answer = await _put(client, relic.id, {"set": {"a": "1"}}, await _login(client), headers)
    assert answer.status_code == 403
    assert store.read_data(config.db_path, "alice", relic.id) == {}


@pytest.mark.parametrize("body", [
    b"", b"not json", b"\xff", b"[]", b"{}", b'"set"', b"null", b"[" * 200_000,
    b'{"set": []}', b'{"set": {"a": 1}}', b'{"set": {"a": null}}', b'{"remove": "a"}', b'{"remove": [1]}',
    b'{"clear": 1}', b'{"clear": null, "set": {}}', b'{"set": {"a": "b"}, "other": 1}',
    b'{"set": {"a": "b"}, "remove": ["a"]}',
])
async def test_anything_but_a_change_is_refused(client, config, relic, body):
    answer = await _put(client, relic.id, body, await _login(client))
    assert (answer.status_code, answer.json()) == (400, {"error": "bad_request"})
    assert store.read_data(config.db_path, "alice", relic.id) == {}


async def test_over_a_cap_is_too_large_and_changes_nothing(client, config, relic):
    cookies = await _login(client)
    await _put(client, relic.id, {"set": {"kept": "1"}}, cookies)
    # The most a full copy can take on the wire: every character escaped.
    full = {"kept": "\x01" * (store.MAX_DATA_BYTES - 4)}
    assert (await _put(client, relic.id, {"set": full}, cookies)).status_code == 204
    for body in ({"set": {"b": "1"}}, b'{"set": {"b": "' + b"x" * (7 * store.MAX_DATA_BYTES) + b'"}}'):
        answer = await _put(client, relic.id, body, cookies)
        assert (answer.status_code, answer.json()) == (413, {"error": "too_large"})
    assert store.read_data(config.db_path, "alice", relic.id) == full
