"""The viewer, the relic's document, its version and its saved data, for its owner and its readers, on the real app."""

import html
import json
import re
from unittest.mock import AsyncMock

import pytest

from tests.test_web_app import _make_config, _needs_web_deps, _patch_app

pytestmark = _needs_web_deps

try:
    from httpx import ASGITransport, AsyncClient
except ImportError:  # pragma: no cover - covered by _needs_web_deps
    pass

from fastapi import Response

from istota import db, user_profiles
from istota.config import UserConfig, WebConfig, refresh_user_profiles_if_changed
from istota.relics import policy, routes, store, viewer
from istota.relics.routes import router
from tests.test_relics_shares import share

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


async def _get(client, path, cookies=None, headers=None):
    client.cookies.clear()
    return await client.get(path, cookies=cookies, headers=headers, follow_redirects=False)


async def _document(client, relic_id, cookies=None, headers=FRAMED):
    client.cookies.clear()
    return await client.get(_url(relic_id, "document"), cookies=cookies, headers=headers, follow_redirects=False)


async def _put(client, relic_id, body, cookies=None, headers=ORIGIN):
    client.cookies.clear()
    kind = {"content": body} if isinstance(body, bytes) else {"json": body}
    return await client.put(_url(relic_id, "data"), cookies=cookies, headers=headers, **kind)


def _seen(answer):
    """Everything a browser gets but the renewal of its own session."""
    headers = {k: v for k, v in answer.headers.items() if k not in ("set-cookie", "vary")}
    return answer.status_code, headers, answer.content


# --- the viewer --------------------------------------------------------------

# What a browser sends when the address is opened.
OPENED = {"sec-fetch-dest": "document", "sec-fetch-site": "none"}


@pytest.fixture(autouse=True)
def bundle(tmp_path, monkeypatch):
    folder = tmp_path / "render" / "relic-viewer"
    folder.mkdir(parents=True)
    (folder / "viewer.js").write_text("run()")
    (folder / "viewer.css").write_text("a{}")
    monkeypatch.setenv("ISTOTA_WEB_RENDER_DIR", str(tmp_path / "render"))
    return folder


async def _viewer(client, relic_id, cookies=None, headers=OPENED):
    return await _get(client, f"/istota/relics/{relic_id}/", cookies, headers)


def _view(answer):
    return json.loads(html.unescape(re.search(r'data-view="([^"]*)"', answer.text)[1]))


async def test_the_viewer_frames_its_own_document_and_no_other(client, config, relic):
    answer = await _viewer(client, relic.id, await _login(client))
    assert (answer.status_code, answer.headers["content-type"]) == (200, "text/html; charset=utf-8")
    for name, value in policy.viewer_headers("https://example.com", _url(relic.id, "document")).items():
        assert answer.headers.get_list(name) == [value], name
    view = _view(answer)
    assert view == {
        "state": "open", "title": "Words", "sandbox": policy.FRAME_SANDBOX, "version": relic.digest, "data_version": 0,
        "document": _url(relic.id, "document"), "data": _url(relic.id, "data"),
        "check": _url(relic.id, "version"), "sign_in": f"/istota/login?next=relic-{relic.id}",
        "device": False,
    }
    # Nothing it holds is the page's content or what was saved.
    assert "Słowa" not in answer.text


async def test_a_title_stays_text(client, config):
    title = "</title><script>alert(1)</script>"
    made = store.save(config.db_path, "alice", slug="x", title=title, source_path="x", content=b"x", max_per_user=50)
    answer = await _viewer(client, made.id, await _login(client))
    assert _view(answer)["title"] == title
    assert "<script>" not in answer.text
    assert f"<title>{html.escape(title)}</title>" in answer.text


async def test_every_refusal_of_the_viewer_reads_the_same(client, config, relic):
    alice, bob = await _login(client), await _login(client, "bob")

    async def both(cookies):
        return [await _viewer(client, relic_id, cookies) for relic_id in (relic.id, UNKNOWN)]

    answers = [*await both(None), *await both(bob), (await both(alice))[1]]
    # An old browser is told so only about a page it may open.
    answers.append(await _viewer(client, relic.id, bob, {}))
    config.relics.enabled = False
    answers.append(await _viewer(client, relic.id, alice))

    # The way back after signing in names the id that was asked for.
    asked = [json.dumps(_seen(a), default=repr).replace(UNKNOWN, relic.id) for a in answers]
    assert len(set(asked)) == 1
    first = answers[0]
    assert first.status_code == 404
    assert _view(first) == {
        "state": "refused", "bot_name": config.bot_name, "sign_in": f"/istota/login?next=relic-{relic.id}"}
    for name, value in policy.message_headers().items():
        assert first.headers.get_list(name) == [value], name


async def test_an_address_that_is_no_id_is_refused_without_repeating_it(client, config):
    answer = await _viewer(client, "a.b;c", await _login(client))
    assert answer.status_code == 404
    assert _view(answer)["sign_in"] == "/istota/login"
    assert "a.b" not in answer.text


@pytest.mark.parametrize("headers", [{}, {"sec-fetch-site": "none"}, {"sec-fetch-dest": "document"}])
async def test_a_browser_whose_frame_would_be_refused_is_told_so(client, config, relic, headers):
    answer = await _viewer(client, relic.id, await _login(client), headers)
    assert answer.status_code == 200
    assert _view(answer) == {"state": "old_browser", "bot_name": config.bot_name}
    assert "frame-src" not in answer.headers["content-security-policy"]


async def test_the_owner_of_a_relic_with_no_file_is_told_to_save_it_again(client, config, relic):
    store.delete_files(config.db_path, relic.id)
    answer = await _viewer(client, relic.id, await _login(client))
    assert _view(answer) == {"state": "missing", "bot_name": config.bot_name}


async def test_a_checkout_without_the_bundle_says_so_whoever_asks(client, config, relic, bundle):
    (bundle / "viewer.js").unlink()
    alice = await _viewer(client, relic.id, await _login(client))
    nobody = await _viewer(client, UNKNOWN)
    assert _seen(alice) == _seen(nobody)
    assert (alice.status_code, alice.headers["content-type"]) == (503, "text/plain; charset=utf-8")
    assert "build the web app" in alice.text


@pytest.mark.parametrize(("hostname", "public", "base", "origin"), [
    ("localhost", "", "http://localhost:8080", "http://localhost:8080"),
    ("localhost:8181", "", "http://127.0.0.1:8181", "http://127.0.0.1:8181"),
    ("localhost:8181", "relics.example.com", "https://relics.example.com", "https://relics.example.com"),
])
def test_the_frame_is_named_at_the_address_the_browser_is_at(client, config, hostname, public, base, origin):
    from istota.webui import app as web

    config.site.hostname, config.site.public_hostname = hostname, public
    assert web._page_origin(_request(base)) == origin


def _request(base):
    from starlette.requests import Request

    return Request({"type": "http", "method": "GET", "path": "/", "query_string": b"",
                    "headers": [(b"host", base.partition("//")[2].encode())]})


async def test_without_sign_in_the_viewer_opens_on_loopback(client, config, relic):
    config.users.pop("bob")
    config.web = WebConfig(enabled=True, auth=["none"], port=8766)
    client.base_url = "http://127.0.0.1:8766"
    answer = await _viewer(client, relic.id)
    assert _view(answer)["state"] == "open"
    assert f"frame-src http://127.0.0.1:8766{_url(relic.id, 'document')};" in answer.headers["content-security-policy"]


async def test_the_viewers_files_are_kept_by_the_browser_that_asked(client, relic):
    page = (await _viewer(client, relic.id, await _login(client))).text
    script = re.search(r'src="([^"]+)"', page)[1]
    style = re.search(r'<link rel="stylesheet" href="([^"]+)"', page)[1]
    for path, body, kind in ((script, "run()", "text/javascript"), (style, "a{}", "text/css")):
        answer = await _get(client, path)
        assert (answer.status_code, answer.text) == (200, body)
        assert answer.headers["content-type"].startswith(kind)
        # `private`: a cache in front of the install would store it with a renewed session cookie.
        assert answer.headers["cache-control"] == "private, max-age=31536000, immutable"
    for wrong in (script.replace("viewer-", "viewer-0"), script.replace(".js", ".html"), script[:-6] + "000.js"):
        assert (await _get(client, wrong)).status_code == 404


# --- the version -------------------------------------------------------------


async def test_an_open_page_learns_of_a_newer_version(client, config, relic):
    cookies = await _login(client)
    opened = _view(await _viewer(client, relic.id, cookies))
    answer = await _get(client, opened["check"], cookies)
    assert (answer.status_code, answer.json()) == (
        200, {"version": opened["version"], "data_version": 0, "device": False})
    assert answer.headers["cache-control"] == "private, no-store"
    store.merge_data(config.db_path, "alice", relic.id, store.DataChange(set={"a": "1"}))
    changed = (await _get(client, opened["check"], cookies)).json()
    assert (changed["version"], changed["data_version"]) == (opened["version"], 1)
    assert _view(await _viewer(client, relic.id, cookies))["data_version"] == 1
    store.save(config.db_path, "alice", slug="words", title="Words", source_path="words.html",
               content=b"<h1>new</h1>", max_per_user=50)
    assert (await _get(client, opened["check"], cookies)).json()["version"] != opened["version"]


def _refused_alike(answers, status, reason):
    """Each answer is the one refusal, whatever it is a refusal of."""
    assert {json.dumps(_seen(a), default=repr) for a in answers} == {json.dumps(_seen(answers[0]), default=repr)}
    assert (answers[0].status_code, answers[0].json()) == (status, {"error": reason})
    assert answers[0].headers["cache-control"] == "private, no-store"


async def test_nobody_else_learns_the_version_and_only_whether_they_are_signed_in(client, config, relic):
    alice, bob = await _login(client), await _login(client, "bob")
    asked = [
        (_url(relic.id, "version"), bob), (_url(UNKNOWN, "version"), bob), (_url(UNKNOWN, "version"), alice),
        (_url("words", "version"), alice),
    ]
    signed_in = [await _get(client, path, cookies) for path, cookies in asked]
    nobody = [await _get(client, path) for path, _cookies in asked]
    config.relics.enabled = False
    signed_in.append(await _get(client, _url(relic.id, "version"), alice))
    nobody.append(await _get(client, _url(relic.id, "version")))
    _refused_alike(signed_in, 403, "no_access")
    _refused_alike(nobody, 401, "unauthorized")


# --- the way back after signing in -------------------------------------------


async def test_signing_in_from_a_relic_lands_on_it(client, relic):
    import istota.webui.app as mod

    client.cookies.clear()
    mod._oauth.nextcloud.authorize_redirect = AsyncMock(return_value=Response("hop"))
    await client.get(f"/istota/login?go=1&next=relic-{relic.id}")
    mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": "alice"})
    answer = await client.get("/istota/callback", follow_redirects=False)
    assert answer.headers["location"] == f"/istota/relics/{relic.id}/"


@pytest.mark.parametrize("key", [
    "relic-", "relic-words", "relic-../../../etc", "relic-0123456789abcdef/x", "relic-0123456789ABCDEF",
    "relic-0123456789abcdef\n", "https://evil.example", "xrelic-0123456789abcdef"])
def test_nothing_but_an_id_becomes_an_address(key):
    from istota.webui.app import _post_login_target

    assert _post_login_target(key) == "/istota/"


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

    assert {_seen(a)[0] for a in refused.values()} == {404}
    first = _seen(refused["nobody"])
    assert {who: _seen(a) for who, a in refused.items() if _seen(a) != first} == {}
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
    assert (first.status_code, first.json()) == (200, {"before": 0, "after": 1})
    again = await _put(client, relic.id, {"set": {"a": "1"}}, cookies)
    assert again.json() == {"before": 1, "after": 1}
    assert first.headers["cache-control"] == "private, no-store"
    assert (await _put(client, relic.id, {"set": {"c": "3"}, "remove": ["a"]}, cookies)).status_code == 200
    assert store.read_data(config.db_path, "alice", relic.id) == {"b": "2", "c": "3"}
    assert (await _put(client, relic.id, {"clear": True, "set": {"d": "4"}}, cookies)).status_code == 200
    assert store.read_data(config.db_path, "alice", relic.id) == {"d": "4"}


async def test_nobody_else_can_write_and_learns_only_whether_they_are_signed_in(client, config, relic):
    alice, bob = await _login(client), await _login(client, "bob")
    change = {"set": {"a": "1"}}
    # The last is refused before the body is looked at.
    asked = [(relic.id, change, bob), (UNKNOWN, change, bob), (UNKNOWN, change, alice), ("words", change, alice),
             (relic.id, b"not json", bob)]
    signed_in = [await _put(client, relic_id, body, cookies) for relic_id, body, cookies in asked]
    nobody = [await _put(client, relic_id, body) for relic_id, body, _cookies in asked]
    config.relics.enabled = False
    signed_in.append(await _put(client, relic.id, change, alice))
    nobody.append(await _put(client, relic.id, change))
    _refused_alike(signed_in, 403, "no_access")
    _refused_alike(nobody, 401, "unauthorized")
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
    assert (await _put(client, relic.id, {"set": full}, cookies)).status_code == 200
    for body in ({"set": {"b": "1"}}, b'{"set": {"b": "' + b"x" * (7 * store.MAX_DATA_BYTES) + b'"}}'):
        answer = await _put(client, relic.id, body, cookies)
        assert (answer.status_code, answer.json()) == (413, {"error": "too_large"})
    assert store.read_data(config.db_path, "alice", relic.id) == full


# --- somebody it is shared with ------------------------------------------------

BOB = store.Reader("user", "bob")
FAMILY = store.Reader("group", "family")
LATER = b"<!doctype html><h1>Saved later</h1>"
DIARY = {"diary": "zanzibar-7"}

#: What a reader without shared entries, a member with no access and nobody get from each route.
#: Shared entries change one of them: a reader's PUT is taken.
ANSWERS = {
    ("GET", "/istota/relics/{relic_id}/"): (200, 404, 404),
    ("GET", "/istota/relics/{relic_id}/document"): (200, 404, 404),
    ("GET", "/istota/relics/{relic_id}/version"): (200, 403, 401),
    ("GET", "/istota/relics/{relic_id}/manifest.webmanifest"): (200, 404, 404),
    ("PUT", "/istota/relics/{relic_id}/data"): (403, 403, 401),
    # The viewer's own file, the same for everybody.
    ("GET", "/istota/relics/viewer-{digest}.{kind}"): (200, 200, 200),
}
ROUTES = sorted((method, route.path) for route in router.routes for method in route.methods - {"HEAD"})


@pytest.fixture
def members(config, monkeypatch):
    """Alice and Bob are the family, and Carol is another member of the install."""
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    config.users["carol"] = UserConfig(display_name="Carol")
    for user, held in config.users.items():
        user_profiles.ensure_profile(config.db_path, user, display_name=held.display_name)
    with db.get_db(config.db_path) as conn:
        db.create_group(conn, "family", kind="group", display_name="Family", created_by="alice")
        for user in ("alice", "bob"):
            db.add_group_member(conn, "family", user, added_by="alice")


def _share(config, relic, *readers, content=PAGE.encode(), **how):
    return share(config.db_path, relic, content=content, readers=readers, **{"by_link": False, **how})[0]


def _save_later(config):
    """What the owner does after sharing: a new version, and entries of their own."""
    store.merge_data(config.db_path, "alice", store.list_for_user(config.db_path, "alice")[0].id,
                     store.DataChange(set=DIARY))
    return store.save(config.db_path, "alice", slug="words", title="Words, new", source_path="words.html",
                      content=LATER, max_per_user=50)


async def _ask(client, method, path, relic_id, cookies=None):
    client.cookies.clear()
    digest = viewer.assets().script.path.partition("viewer-")[2].removesuffix(".js")
    return await client.request(
        method, path.format(relic_id=relic_id, digest=digest, kind="js"), cookies=cookies, follow_redirects=False,
        headers={**ORIGIN, **FRAMED}, json={"set": {"a": "1"}} if method == "PUT" else None)


@pytest.mark.parametrize("together", [False, True])
@pytest.mark.parametrize(("method", "path"), ROUTES)
async def test_every_route_answers_a_reader_with_the_shared_version_alone(
    client, config, relic, members, method, path, together,
):
    assert (method, path) in ANSWERS, "decide what a reader gets from this route"
    made = _share(config, relic, BOB, together=together)
    writes = together and method == "PUT"
    live = _save_later(config)
    bob, carol = await _login(client, "bob"), await _login(client, "carol")
    reader = await _ask(client, method, path, relic.id, bob)
    stranger = await _ask(client, method, path, relic.id, carol)
    nobody = await _ask(client, method, path, relic.id)
    allowed, *refused = ANSWERS[method, path]
    assert (reader.status_code, stranger.status_code, nobody.status_code) == (200 if writes else allowed, *refused)

    entries = () if together else (*DIARY, *DIARY.values())
    for answer, private in (
        (reader, (live.title, live.digest, "Saved later", *entries, "?k=")),
        (stranger, (relic.title, made.digest, live.digest, made.id, "Alice", "alice")),
    ):
        said = json.dumps(_seen(answer), default=repr)
        assert [word for word in private if word in said] == []
        assert "location" not in answer.headers
    assert _seen(stranger) == _seen(await _ask(client, method, path, relic.id, carol))
    unknown = json.dumps(_seen(await _ask(client, method, path, UNKNOWN, carol)), default=repr)
    assert json.dumps(_seen(stranger), default=repr) == unknown.replace(UNKNOWN, relic.id)
    assert store.read_data(config.db_path, "alice", relic.id) == {**DIARY, **({"a": "1"} if writes else {})}


async def test_the_owner_gets_what_the_reader_must_not(client, config, relic, members):
    """The control of the walk above: each of those words is there to be seen."""
    _share(config, relic, BOB)
    live, alice = _save_later(config), await _login(client)
    said = "".join([(await _ask(client, method, path, relic.id, alice)).text for method, path in ROUTES])
    for word in (live.title, live.digest, "Saved later", *DIARY, *DIARY.values()):
        assert word in said, word


async def test_a_reader_s_page_keeps_their_entries_in_their_own_browser(client, config, relic, members):
    made = _share(config, relic, FAMILY)
    live = _save_later(config)
    answer = await _viewer(client, relic.id, await _login(client, "bob"))
    for name, value in policy.viewer_headers("https://example.com", _url(relic.id, "document")).items():
        assert answer.headers.get_list(name) == [value], name
    shown = {
        "state": "open", "title": "Words", "sandbox": policy.FRAME_SANDBOX, "version": relic.digest,
        "document": _url(relic.id, "document"), "check": _url(relic.id, "version"),
        "sign_in": f"/istota/login?next=relic-{relic.id}", "device": False,
        "shared": f"{made.id}:bob", "line": {"kind": "reader", "name": "Alice"},
    }
    assert _view(answer) == shown
    inside = await _document(client, relic.id, await _login(client, "bob"))
    assert "<h1>Słowa</h1>" in inside.text and "(null, " in inside.text
    for name, value in policy.document_headers().items():
        assert inside.headers.get_list(name) == [value], name
    # The page is not told whose entries it has, or whom it is shared with.
    assert made.id not in inside.text and "bob" not in inside.text

    # The owner is a member of the group too, and still gets their own page.
    own = _view(await _viewer(client, relic.id, await _login(client)))
    assert (own["title"], own["data"]) == (live.title, _url(relic.id, "data")) and "shared" not in own


async def test_a_reader_of_later_versions_gets_each_and_none_of_the_entries(client, config, relic, members):
    _share(config, relic, BOB, follows=True)
    live, bob = _save_later(config), await _login(client, "bob")
    view = _view(await _viewer(client, relic.id, bob))
    assert (view["title"], view["version"]) == (live.title, live.digest) and "data_version" not in view
    inside = await _document(client, relic.id, bob)
    assert "Saved later" in inside.text and "zanzibar-7" not in inside.text
    manifest = (await _get(client, _url(relic.id, "manifest.webmanifest"), bob)).json()
    assert (manifest["name"], manifest["start_url"]) == (live.title, _url(relic.id, ""))


async def test_an_open_page_of_a_reader_learns_of_the_version_shared_next(client, config, relic, members):
    _share(config, relic, BOB)
    bob = await _login(client, "bob")

    async def version():
        return (await _get(client, _url(relic.id, "version"), bob)).json()

    first = {"version": relic.digest, "data_version": None, "device": False}
    assert await version() == first
    live = _save_later(config)
    assert await version() == first
    _share(config, relic, BOB, content=LATER)
    assert await version() == {**first, "version": live.digest}


async def test_readers_with_shared_entries_use_the_owner_s_in_the_version_shared(client, config, relic, members):
    made = _share(config, relic, FAMILY, together=True)
    live, bob = _save_later(config), await _login(client, "bob")
    assert _view(await _viewer(client, relic.id, bob)) == {
        "state": "open", "title": "Words", "sandbox": policy.FRAME_SANDBOX, "version": relic.digest,
        "document": _url(relic.id, "document"), "check": _url(relic.id, "version"),
        "sign_in": f"/istota/login?next=relic-{relic.id}", "device": False,
        "data": _url(relic.id, "data"), "data_version": 1, "line": {"kind": "reader_together", "name": "Alice"},
    }
    inside = await _document(client, relic.id, bob)
    assert "<h1>Słowa</h1>" in inside.text and "zanzibar-7" in inside.text
    assert made.id not in inside.text and "bob" not in inside.text
    for name, value in policy.document_headers().items():
        assert inside.headers.get_list(name) == [value], name

    written = await _put(client, relic.id, {"set": {"milk": "2 l"}, "remove": ["no such key"]}, bob)
    assert (written.status_code, written.json()) == (200, {"before": 1, "after": 2})
    alice = await _login(client)
    for cookies, version in ((bob, relic.digest), (alice, live.digest)):
        assert (await _get(client, _url(relic.id, "version"), cookies)).json() == {
            "version": version, "data_version": 2, "device": False}
        page = (await _document(client, relic.id, cookies)).text
        assert "2 l" in page and "zanzibar-7" in page


async def test_a_link_reaches_none_of_the_entries_its_share_s_readers_use(client, config, relic, members):
    made, token = share(config.db_path, relic, content=PAGE.encode(), readers=[BOB], together=True)
    assert made.together and made.by_link
    _save_later(config)
    for user in ("bob", "alice", None):
        cookies = await _login(client, user) if user else None
        view = _view(await _get(client, f"/r/{token}", cookies, OPENED))
        assert (view["shared"], view["line"]["kind"]) == (made.id, "link")
        assert "data" not in view and "data_version" not in view and "check" not in view
        inside = await _get(client, view["document"], cookies, FRAMED)
        assert "(null, " in inside.text and "zanzibar-7" not in inside.text
        for address in (f"/r/{token}", f"/r/{token}/data", f"/r/{store.frame_key(token)}/data", view["document"]):
            client.cookies.clear()
            answer = await client.put(address, json={"clear": True}, cookies=cookies, headers=ORIGIN)
            assert answer.status_code == 405, address
    # The link lets nobody in at the relic's own address either.
    for cookies, status in ((None, 401), (await _login(client, "carol"), 403)):
        assert (await _put(client, relic.id, {"clear": True}, cookies)).status_code == status
    assert store.read_data(config.db_path, "alice", relic.id) == DIARY


async def test_a_reader_with_entries_of_their_own_writes_nothing_here(client, config, relic, members):
    """Told apart from having no access: their page is still open to them."""
    _share(config, relic, BOB)
    bob = await _login(client, "bob")
    for body in ({"set": {"a": "1"}}, b"not json"):
        _refused_alike([await _put(client, relic.id, body, bob)], 403, "apart")
    assert store.read_data(config.db_path, "alice", relic.id) == {}


@pytest.mark.parametrize(("why", "reason"), [
    ("stopped", "no_access"), ("left the group", "no_access"), ("the relic is removed", "no_access"),
    ("kept apart", "apart"),
])
async def test_a_reader_who_lost_the_entries_while_sending_writes_nothing(
    client, config, relic, members, monkeypatch, why, reason,
):
    _share(config, relic, FAMILY, together=True)
    _save_later(config)
    real, bob = routes.read_bounded_body, await _login(client, "bob")

    async def slowly(*args):
        body = await real(*args)
        if why == "stopped":
            store.unshare(config.db_path, "alice", relic.id)
        elif why == "left the group":
            with db.get_db(config.db_path) as conn:
                assert db.end_group_membership(conn, "family", "bob", ended_by="alice")
        elif why == "the relic is removed":
            store.remove(config.db_path, "alice", relic.id)
        else:
            _share(config, relic, FAMILY, content=LATER)
        return body

    monkeypatch.setattr(routes, "read_bounded_body", slowly)
    _refused_alike([await _put(client, relic.id, {"set": {"a": "1"}}, bob)], 403, reason)
    left = None if why == "the relic is removed" else DIARY
    assert store.read_data(config.db_path, "alice", relic.id) == left


@pytest.mark.parametrize(("readers", "how", "people", "groups"), [
    ((BOB,), {}, 1, 0),
    ((BOB, store.Reader("user", "carol"), FAMILY), {"by_link": True}, 2, 1),
    ((FAMILY,), {}, 0, 1),
    # Neither lets anybody in now.
    ((BOB, store.Reader("user", "dave"), store.Reader("group", "team")), {}, 1, 0),
])
async def test_the_owner_is_told_whom_their_entries_are_shared_with(
    client, config, relic, members, readers, how, people, groups,
):
    alice = await _login(client)
    _share(config, relic, *readers, **how)
    assert "line" not in _view(await _viewer(client, relic.id, alice))
    _share(config, relic, *readers, together=True, **how)
    line = {"kind": "owner_together", "people": people, "groups": groups}
    view = _view(await _viewer(client, relic.id, alice))
    assert view["line"] == line and view["data"] == _url(relic.id, "data")
    # A device acts for the owner, so whoever holds it is told the same.
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        device = {f"istota_relic_{relic.id}": store.allow_device(conn, "alice", relic.id, "Tablet")}
    assert _view(await _viewer(client, relic.id, device))["line"] == line


@pytest.mark.parametrize("why", ["nobody can open it", "the copy is lost", "stopped"])
async def test_the_owner_is_not_told_of_entries_that_reach_nobody(client, config, relic, members, why):
    _share(config, relic, store.Reader("group", "team") if why == "nobody can open it" else BOB, together=True)
    if why == "the copy is lost":
        [copy] = store.relics_dir(config.db_path).glob("*.shared.html")
        copy.unlink()
    elif why == "stopped":
        store.unshare(config.db_path, "alice", relic.id)
    assert "line" not in _view(await _viewer(client, relic.id, await _login(client)))


@pytest.mark.parametrize("why", ["left the group", "stopped", "the owner is not in the config", "the copy is lost",
                                 "the owner is disabled", "switched off"])
async def test_a_reader_is_out_on_the_next_request(client, config, relic, members, monkeypatch, why):
    _share(config, relic, FAMILY)
    bob = await _login(client, "bob")

    async def asked(relic_id):
        answers = [await _ask(client, method, path, relic_id, bob) for method, path in ROUTES]
        return [a.status_code for a in answers], json.dumps([_seen(a) for a in answers], default=repr)

    assert (await asked(relic.id))[0] == [ANSWERS[route][0] for route in ROUTES]
    if why == "left the group":
        with db.get_db(config.db_path) as conn:
            assert db.end_group_membership(conn, "family", "bob", ended_by="alice")
    elif why == "stopped":
        store.unshare(config.db_path, "alice", relic.id)
    elif why == "the owner is not in the config":
        # Up to date first, or the next request reads her profile back in.
        refresh_user_profiles_if_changed(config)
        config.users.pop("alice")
    elif why == "the copy is lost":
        [copy] = store.relics_dir(config.db_path).glob("*.shared.html")
        copy.unlink()
    elif why == "the owner is disabled":
        real = store.current_epoch
        monkeypatch.setattr(store, "current_epoch", lambda conn, user: None if user == "alice" else real(conn, user))
    else:
        config.relics.enabled = False
    statuses, said = await asked(relic.id)
    assert statuses == [ANSWERS[route][1] for route in ROUTES]
    assert said == (await asked(UNKNOWN))[1].replace(UNKNOWN, relic.id)


async def test_a_shared_copy_outlives_the_owner_s_own_file(client, config, relic, members, caplog):
    _share(config, relic, BOB)
    bob = await _login(client, "bob")
    (store.relics_dir(config.db_path) / f"{relic.id}.html").unlink()
    assert _view(await _viewer(client, relic.id, bob))["state"] == "open"
    assert "Słowa" in (await _document(client, relic.id, bob)).text
    assert _view(await _viewer(client, relic.id, await _login(client)))["state"] == "missing"
    # An altered copy is refused, and the live page never comes instead.
    _save_later(config)
    [copy] = store.relics_dir(config.db_path).glob("*.shared.html")
    copy.write_bytes(b"<!doctype html>altered")
    assert (await _document(client, relic.id, bob)).status_code == 404
    assert "copy_missing" in caplog.text


async def test_an_old_browser_of_a_reader_is_told_of_the_version_shared(client, config, relic, members):
    _share(config, relic, BOB)
    _save_later(config)
    answer = await _viewer(client, relic.id, await _login(client, "bob"), {})
    assert (answer.status_code, _view(answer)["state"]) == (200, "old_browser")
    assert "<title>Words</title>" in answer.text


async def test_a_device_answers_before_the_reader_who_holds_it(client, config, relic, members):
    _share(config, relic, BOB)
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        device = {f"istota_relic_{relic.id}": store.allow_device(conn, "alice", relic.id, "Tablet")}
    view = _view(await _viewer(client, relic.id, {**dict(await _login(client, "bob")), **device}))
    assert view["device"] is True and view["data"] == _url(relic.id, "data") and "shared" not in view


async def test_the_reader_s_address_and_the_link_are_two_ways_in(client, config, relic, members):
    """A share by link alone lets no member in, and one with readers alone has no link."""
    _share(config, relic, by_link=True)
    bob = await _login(client, "bob")
    assert (await _viewer(client, relic.id, bob)).status_code == 404
    _share(config, relic, BOB)
    assert (await _viewer(client, relic.id, bob)).status_code == 200
    assert (await _viewer(client, relic.id)).status_code == 404
