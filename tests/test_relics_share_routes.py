"""What a share address answers to somebody with no account, on the real app."""

import hashlib
import json
import logging

import pytest

from tests.test_web_app import _needs_web_deps

pytestmark = _needs_web_deps

from istota import db, user_profiles
from istota.config import WebConfig
from istota.relics import policy, store
from istota.webui import auth
from tests import test_relics_routes as routes
from tests.test_relics_routes import FRAMED, OPENED, PAGE, _get, _login, _view
from tests.test_relics_shares import share

config, relic, client, bundle = routes.config, routes.relic, routes.client, routes.bundle

UNKNOWN = "x" * 43
OLD = {}
LIVE = b"<!doctype html><h1>Saved later</h1>"


@pytest.fixture(autouse=True)
def quiet(config, monkeypatch):
    from istota.relics import share_routes

    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    for user, held in config.users.items():
        user_profiles.ensure_profile(config.db_path, user, display_name=held.display_name)
    share_routes.reset_limits()


def _shared(config, relic, **how):
    return share(config.db_path, relic, content=PAGE.encode(), **how)[1]


async def _open(client, token, cookies=None, headers=OPENED):
    return await _get(client, f"/r/{token}", cookies, headers)


async def _framed(client, token, cookies=None, headers=FRAMED):
    return await _get(client, f"/r/{store.frame_key(token)}/document", cookies, headers)


def _all(answer):
    return answer.status_code, dict(answer.headers), answer.content


def _save(config, content):
    return store.save(config.db_path, "alice", slug="words", title="Words, new", source_path="words.html",
                      content=content, max_per_user=50)


# --- what a visitor gets -------------------------------------------------------


async def test_the_link_opens_the_page_with_no_account(client, config, relic):
    token = _shared(config, relic)
    made = store.share_of(config.db_path, "alice", relic.id)
    page = await _open(client, token)
    document = f"/r/{store.frame_key(token)}/document"
    assert (page.status_code, page.headers["content-type"]) == (200, "text/html; charset=utf-8")
    expected = policy.viewer_headers("https://example.com", document)
    for name, value in {**expected, "X-Robots-Tag": "noindex, nofollow"}.items():
        assert page.headers.get_list(name) == [value], name
    assert _view(page) == {
        "state": "open", "shared": made.id, "title": "Words", "sandbox": policy.FRAME_SANDBOX,
        "document": document, "line": {"kind": "link", "name": config.bot_name},
    }
    inside = await _get(client, document, None, FRAMED)
    assert (inside.status_code, inside.headers["content-type"]) == (200, "text/html; charset=utf-8")
    for name, value in {**policy.document_headers(), "X-Robots-Tag": "noindex, nofollow"}.items():
        assert inside.headers.get_list(name) == [value], name
    assert "<h1>Słowa</h1>" in inside.text


async def test_the_page_is_never_told_the_link_people_open(client, config, relic):
    """The page's code reads its own address, and three browsers of four let it out."""
    token = _shared(config, relic)
    inside = await _framed(client, token)
    assert inside.status_code == 200 and token not in inside.text
    assert (await _open(client, store.frame_key(token))).status_code == 404
    assert (await _get(client, f"/r/{token}/document", None, FRAMED)).status_code == 404


async def test_a_visitor_never_gets_what_the_owner_saved(client, config, relic):
    store.merge_data(config.db_path, "alice", relic.id, store.DataChange(set={"diary": "zanzibar-7"}))
    for follows in (False, True):
        token = _shared(config, relic, follows=follows)
        for cookies in (None, await _login(client)):
            for answer in (await _open(client, token, cookies), await _framed(client, token, cookies)):
                assert answer.status_code == 200
                assert "zanzibar-7" not in answer.text and "diary" not in answer.text


async def test_nothing_says_whose_it_is_or_where_it_came_from(client, config, relic):
    token = _shared(config, relic, follows=True)
    for answer in (await _open(client, token), await _framed(client, token)):
        said = json.dumps(_all(answer), default=repr)
        for private in ("alice", "Alice", relic.id, "words.html", relic.digest, "/istota/api", "login"):
            assert private not in said, private


async def test_a_share_has_no_data_version_or_manifest(client, config, relic):
    token = _shared(config, relic)
    for key in (token, store.frame_key(token)):
        for what in ("data", "version", "manifest.webmanifest", "source", "", "document/"):
            answer = await _get(client, f"/r/{key}/{what}", None, FRAMED)
            assert answer.status_code == 404, what
            assert "location" not in answer.headers
        client.cookies.clear()
        wrote = await client.put(f"/r/{key}/data", json={"set": {"a": "1"}}, headers=routes.ORIGIN)
        assert wrote.status_code in (404, 405)
    assert "data_version" not in (await _open(client, token)).text
    assert store.read_data(config.db_path, "alice", relic.id) == {}


async def test_who_asks_changes_nothing(client, config, relic, monkeypatch):
    """The owner, another member, an administrator and a device let in see what a visitor sees."""
    # A session old enough to be renewed, which would show in the answer.
    monkeypatch.setattr("istota.webui.request_guards._SESSION_RENEW_SECONDS", 0)
    token = _shared(config, relic)
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        device = {f"istota_relic_{relic.id}": store.allow_device(conn, "alice", relic.id, "Phone")}
    alice, bob = dict(await _login(client)), dict(await _login(client, "bob"))
    for ask in (_open, _framed):
        for asked in (token, UNKNOWN):
            nobody = _all(await ask(client, asked))
            for cookies in (alice, bob, device, {**alice, **device}, {"istota_session": "rubbish"}):
                assert _all(await ask(client, asked, cookies)) == nobody
    # The control: the same cookies do open the relic at its own address.
    own = await _get(client, f"/istota/relics/{relic.id}/", alice, OPENED)
    assert own.status_code == 200 and "istota_session" in own.headers["set-cookie"]
    assert (await _get(client, f"/istota/relics/{relic.id}/", device, OPENED)).status_code == 200


# --- which version ---------------------------------------------------------------


async def test_this_version_stays_and_a_later_one_follows(client, config, relic):
    token = _shared(config, relic)
    _save(config, LIVE)
    store.reconcile(config.db_path)
    assert "Słowa" in (await _framed(client, token)).text
    assert _view(await _open(client, token))["title"] == "Words"
    share(config.db_path, relic, content=LIVE, follows=True)
    assert "Saved later" in (await _framed(client, token)).text
    _save(config, b"<!doctype html><h1>And later still</h1>")
    assert "And later still" in (await _framed(client, token)).text


async def test_a_lost_copy_is_an_ended_link(client, config, relic, caplog):
    token = _shared(config, relic)
    [copy] = store.relics_dir(config.db_path).glob("*.shared.html")
    copy.unlink()
    assert _all(await _open(client, token)) == _all(await _open(client, UNKNOWN))
    assert _all(await _framed(client, token)) == _all(await _framed(client, UNKNOWN))
    assert "copy_missing" in caplog.text and relic.id in caplog.text


# --- a link that opens nothing -----------------------------------------------------


ENDED = ["stopped", "expired", "relic removed", "user gone", "account disabled", "switched off", "owner removed"]


@pytest.mark.parametrize("why", ENDED)
async def test_every_ended_link_reads_as_one_that_never_was(client, config, relic, monkeypatch, why):
    token = _shared(config, relic)
    assert (await _open(client, token)).status_code == (await _framed(client, token)).status_code == 200
    unknown = [_all(await _open(client, UNKNOWN)), _all(await _framed(client, UNKNOWN))]
    if why == "stopped":
        store.unshare(config.db_path, "alice", relic.id)
    elif why == "expired":
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE relic_shares SET expires_at = datetime('now', '-1 second')")
    elif why == "relic removed":
        store.remove(config.db_path, "alice", relic.id)
    elif why == "user gone":
        config.users.pop("alice")
    elif why == "account disabled":
        monkeypatch.setattr(store, "current_epoch", lambda conn, user_id: None)
    elif why == "switched off":
        config.relics.enabled = False
    else:
        from istota.maintenance import removal_archive

        removal_archive.remove_user(config, "alice")
        config.users.pop("alice", None)
    assert [_all(await _open(client, token)), _all(await _framed(client, token))] == unknown


async def test_the_refusal_has_no_way_in_and_no_title(client, config, relic):
    answer = await _open(client, UNKNOWN)
    assert answer.status_code == 404
    assert _view(answer) == {"state": "ended", "bot_name": config.bot_name}
    for name, value in {**policy.message_headers(), "X-Robots-Tag": "noindex, nofollow"}.items():
        assert answer.headers.get_list(name) == [value], name
    assert "Words" not in answer.text and "login" not in answer.text


@pytest.mark.parametrize("odd", ["", "short", "x" * 44, "x" * 5000, "%2e%2e", "a/b/c", "x" * 43 + "/", "%C5%82" * 43])
async def test_an_address_of_another_shape_is_an_unknown_one(client, config, relic, odd):
    answer = await _open(client, odd)
    assert _all(answer) == _all(await _open(client, UNKNOWN))


async def test_a_disabled_account_ends_the_link_and_a_sign_out_does_not(client, config, relic):
    token = _shared(config, relic)
    with db.get_db(config.db_path) as conn:
        auth.retire_sessions_in(conn, "alice")
    assert (await _open(client, token)).status_code == 200


# --- the same guard as a relic of one's own ------------------------------------------


@pytest.mark.parametrize("headers", [
    {}, {"sec-fetch-dest": "document", "sec-fetch-site": "none"}, {"sec-fetch-dest": "iframe"},
    {"sec-fetch-dest": "iframe", "sec-fetch-site": "cross-site"},
    {"sec-fetch-dest": "empty", "sec-fetch-site": "same-origin"},
])
async def test_only_the_frame_gets_the_document(client, config, relic, headers):
    token = _shared(config, relic)
    refused = await _framed(client, token, headers=headers)
    assert (refused.status_code, refused.text) == (404, "Not found")
    assert refused.headers["content-security-policy"] == policy.document_headers()["Content-Security-Policy"]
    assert "location" not in refused.headers


async def test_an_old_browser_is_told(client, config, relic):
    token = _shared(config, relic)
    answer = await _open(client, token, headers=OLD)
    assert (answer.status_code, _view(answer)) == (200, {"state": "old_browser", "bot_name": config.bot_name})
    # And not told by it whether a link is one.
    assert _view(await _open(client, UNKNOWN, headers=OLD))["state"] == "ended"


async def test_without_a_web_build_every_link_says_the_same(client, config, relic, bundle):
    token = _shared(config, relic)
    (bundle / "viewer.js").unlink()
    answers = [_all(await _open(client, value)) for value in (token, UNKNOWN)]
    assert answers[0] == answers[1] and answers[0][0] == 503


async def test_a_title_stays_text(client, config):
    title = "</title><script>alert(1)</script>"
    made = store.save(config.db_path, "alice", slug="x", title=title, source_path="x", content=PAGE.encode(),
                      max_per_user=50)
    answer = await _open(client, _shared(config, made))
    assert _view(answer)["title"] == title and "<script>" not in answer.text


# --- limits --------------------------------------------------------------------------


async def test_one_link_is_limited_and_another_is_not(client, config, relic, monkeypatch):
    from istota.relics import share_routes

    token = _shared(config, relic)
    other = store.save(config.db_path, "alice", slug="other", title="Other", source_path="x", content=PAGE.encode(),
                       max_per_user=50)
    also = _shared(config, other)
    monkeypatch.setattr(share_routes, "SHARE_MAX_HITS", 4)
    share_routes.reset_limits()
    for _ in range(2):
        assert (await _open(client, token)).status_code == (await _framed(client, token)).status_code == 200
    for refused in (await _open(client, token), await _framed(client, token)):
        assert refused.status_code == 429 and int(refused.headers["retry-after"]) > 0
        assert "Words" not in refused.text and "Słowa" not in refused.text
    assert (await _open(client, also)).status_code == 200


async def test_an_address_is_limited_before_anything_is_looked_up(client, config, relic, monkeypatch):
    from istota.relics import share_routes
    from istota.webui import app as mod

    token = _shared(config, relic)
    config.web = WebConfig(enabled=True, trusted_proxy_hops=1)
    monkeypatch.setattr(share_routes, "ADDRESS_MAX_HITS", 3)
    share_routes.reset_limits()

    async def ask(value, address):
        return (await _open(client, value, headers={**OPENED, "x-forwarded-for": address})).status_code

    assert mod._config is config
    assert [await ask(UNKNOWN, "203.0.113.7") for _ in range(4)] == [404, 404, 404, 429]
    looked = []
    monkeypatch.setattr(store, "share_for_token", lambda *args: looked.append(args))
    assert await ask(token, "203.0.113.7") == 429 and looked == []
    assert await ask(UNKNOWN, "203.0.113.8") == 404


async def test_guesses_do_not_use_up_a_link_s_allowance(client, config, relic, monkeypatch):
    from istota.relics import share_routes

    token = _shared(config, relic)
    monkeypatch.setattr(share_routes, "SHARE_MAX_HITS", 2)
    share_routes.reset_limits()
    for n in range(20):
        await _open(client, f"{n:0>43}")
    assert len(share_routes._share_window) == 0
    assert (await _open(client, token)).status_code == 200


async def test_no_request_writes_to_the_database(client, config, relic):
    token = _shared(config, relic)
    with db.get_db(config.db_path) as conn:
        version = conn.execute("PRAGMA data_version").fetchone()[0]
        for value in (token, UNKNOWN):
            await _open(client, value)
            await _framed(client, value)
        assert conn.execute("PRAGMA data_version").fetchone()[0] == version


async def test_no_log_line_has_the_link(client, config, relic, caplog):
    caplog.set_level(logging.DEBUG)
    token = _shared(config, relic)
    for path in store.relics_dir(config.db_path).glob("*.shared.html"):
        path.write_bytes(LIVE)
    await _open(client, token)
    await _framed(client, token)
    text = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("istota"))
    assert "copy_missing" in text
    assert token not in text and store.frame_key(token) not in text


# --- the preview the owner looks at before sharing from chat ---------------------------


def _link(config, relic, *, content=PAGE.encode(), ttl=900):
    from istota.webui import secret_links

    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        token, link = secret_links.issue(
            conn, user_id="alice", intent="relic_share",
            params={"relic_id": relic.id, "digest": hashlib.sha256(content).hexdigest(), "clean": True},
            task_id=7, room_token="room", ttl_seconds=ttl)
    return token, link, secret_links.preview_key(link, token)


async def test_the_preview_is_what_a_visitor_will_see(client, config, relic):
    store.merge_data(config.db_path, "alice", relic.id, store.DataChange(set={"diary": "zanzibar-7"}))
    token, _link_, key = _link(config, relic)
    page = await _get(client, f"/istota/relics/preview/{key}/", None, OPENED)
    assert page.status_code == 200
    document = f"/istota/relics/preview/{key}/document"
    assert _view(page) == {
        "state": "open", "title": "Words", "sandbox": policy.FRAME_SANDBOX, "document": document,
        "line": {"kind": "preview"},
    }
    for name, value in policy.viewer_headers("https://example.com", document).items():
        assert page.headers.get_list(name) == [value], name
    inside = await _get(client, document, None, FRAMED)
    assert "<h1>Słowa</h1>" in inside.text and "zanzibar-7" not in inside.text
    for name, value in policy.document_headers().items():
        assert inside.headers.get_list(name) == [value], name
    # The page under it is untrusted, and must not learn what would approve it.
    for answer in (page, inside):
        assert token not in answer.text and token not in key


async def test_the_source_is_shown_as_text(client, config, relic):
    _token, _link_, key = _link(config, relic)
    answer = await _get(client, f"/istota/relics/preview/{key}/source", None, OPENED)
    assert (answer.status_code, answer.text) == (200, PAGE)
    assert answer.headers["content-type"] == "text/plain; charset=utf-8"
    assert answer.headers["x-content-type-options"] == "nosniff"
    assert "sandbox;" in answer.headers["content-security-policy"] + ";"
    assert "default-src 'none'" in answer.headers["content-security-policy"]
    assert "no-store" in answer.headers["cache-control"]


@pytest.mark.parametrize("why", ["used", "expired", "saved again", "relic gone", "user gone", "off", "another key",
                                 "another link"])
async def test_the_preview_ends_with_its_link(client, config, relic, why):
    from istota.webui import secret_links

    _token, link, key = _link(config, relic)
    if why == "used":
        with db.get_db(config.db_path) as conn:
            secret_links.spend(conn, link.id, "shared")
    elif why == "expired":
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE secret_links SET expires_at = '2020-01-01 00:00:00.000000'")
    elif why == "saved again":
        _save(config, LIVE)
    elif why == "relic gone":
        store.remove(config.db_path, "alice", relic.id)
    elif why == "user gone":
        config.users.pop("alice")
    elif why == "off":
        config.relics.enabled = False
    elif why == "another key":
        key = f"{link.id}-{UNKNOWN}"
    else:
        with db.get_db(config.db_path) as conn:
            token, device = secret_links.issue(conn, user_id="alice", intent="relic_device",
                                               params={"relic_id": relic.id}, task_id=8, room_token="room",
                                               ttl_seconds=900)
        key = secret_links.preview_key(device, token)
    for what, headers in (("", OPENED), ("document", FRAMED), ("source", OPENED)):
        answer = await _get(client, f"/istota/relics/preview/{key}/{what}", None, headers)
        unknown = await _get(client, f"/istota/relics/preview/1-{UNKNOWN}/{what}", None, headers)
        assert answer.status_code == 404
        assert _all(answer) == _all(unknown), what


def test_the_preview_key_is_not_the_link():
    from istota.webui import secret_links

    link = secret_links.SecretLink(id=5, user_id="alice", intent="relic_share", params={}, task_id=1, room_token="",
                                   expires_at="")
    key = secret_links.preview_key(link, UNKNOWN)
    number, mac = key.split("-", 1)
    assert number == "5" and len(mac) == 43
    assert UNKNOWN not in key and hashlib.sha256(UNKNOWN.encode()).hexdigest() not in key


