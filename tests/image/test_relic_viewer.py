"""A relic in the real viewer, served by the real routes, in real Chrome.

`test_relic_sandbox.py` holds the policy to what it closes, with a server of its
own. This is the composed page, the built viewer and the app: the app runs in
this process on loopback, and `relic_viewer_run.py` reaches it from the browser
image. The probe's unprotected arm runs in the same browser, so a way out that
nothing took here is not counted as closed.

Every case runs three times in the same browser: at the owner's address, there
again as a member it is shared with, whose entries are the owner's, and at the
public address of a share, where the owner is signed in.

Negative control: `RELIC_PROBE_WITHOUT` names headers the app leaves off both
documents, as in that test. Without `Content-Security-Policy` and
`Connection-Allowlist`, `test_nothing_leaves_a_page_the_app_served`,
`test_nothing_leaves_a_page_opened_by_a_reader_with_shared_entries` and
`test_nothing_leaves_a_page_opened_by_its_public_link` go red.

`RELIC_VIEWER_PICTURES=<dir>` keeps a picture of each notice, phone and desktop,
light and dark, and the report itself.
"""

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from istota import db
from istota.config import UserConfig
from istota.lib.rate_limit import SlidingWindow
from istota.relics import policy, share_routes, store
from istota.webui import secret_links
from tests.test_web_app import _make_config, _patch_app

from .conftest import REPO, assert_ok, run_in
from .test_browser_image import browser_image, render_bundles  # noqa: F401 - the fixtures
from .test_relic_sandbox import FRAME_CASES, INSIDE, MUST_REACH

pytestmark = pytest.mark.image


def _leave_off(patch, names):
    """The app with some of its headers missing, which is what the control runs."""
    for name in ("document_headers", "viewer_headers"):
        real = getattr(policy, name)
        patch.setattr(policy, name, lambda *args, _real=real: {k: v for k, v in _real(*args).items() if k not in names})


def _host_address() -> str:
    """Where a container reaches this process, on no address another machine reaches."""
    if sys.platform == "darwin":
        return "127.0.0.1"
    bridge = subprocess.run(["docker", "network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}"],
                            capture_output=True, text=True, check=True, timeout=60)
    return bridge.stdout.strip()


async def _session_cookie(app, user) -> str:
    from httpx import ASGITransport, AsyncClient

    import istota.webui.app as mod

    mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": user})
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://example.com") as client:
        answer = await client.get("/istota/callback", follow_redirects=False)
    return answer.cookies["istota_session"]


@pytest.fixture(scope="module")
def report(browser_image, render_bundles, tmp_path_factory):  # noqa: F811
    import uvicorn

    tmp = tmp_path_factory.mktemp("relic-viewer")
    config = _make_config(tmp, users={"alice": UserConfig(display_name="Alice"), "bob": UserConfig()})
    app = _patch_app(config)
    requests = []

    async def with_saving(scope, receive, send):
        """The app, with what a save by the agent would do beside it, and a note of each request."""
        if scope["type"] == "http" and scope["path"] == "/test/save":
            body, more = b"", True
            while more:
                message = await receive()
                body, more = body + message.get("body", b""), message.get("more_body", False)
            slug = scope["query_string"].decode()
            made = store.save(config.db_path, "alice", slug=slug, title=slug, source_path=slug, content=body, max_per_user=500)
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": made.id.encode()})
            return

        if scope["type"] == "http" and scope["path"] in (
            "/test/share", "/test/share-together", "/test/unshare", "/test/preview",
        ):
            relic_id = scope["query_string"].decode()
            digest = store.document_digest(config.db_path, relic_id)
            with db.get_db(config.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                if scope["path"] in ("/test/share", "/test/share-together"):
                    together = scope["path"] == "/test/share-together"
                    _, token = store.share(
                        conn, config.db_path, "alice", relic_id, digest=digest, follows=False, days=30, via="web",
                        readers=(store.Reader("user", "bob"),) if together else (), by_link=True, together=together)
                    answer = json.dumps({"token": token, "frame": store.frame_key(token)})
                elif scope["path"] == "/test/preview":
                    token, link = secret_links.issue(
                        conn, user_id="alice", intent="relic_share", params={"relic_id": relic_id, "digest": digest},
                        task_id=0, room_token="", ttl_seconds=900)
                    answer = share_routes.preview_address(secret_links.preview_key(link, token))
                else:
                    store.end_shares(conn, "relic_id = ?", (relic_id,))
                    answer = ""
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": answer.encode()})
            return

        if scope["type"] == "http" and scope["path"] in ("/test/allow", "/test/forget"):
            relic_id = scope["query_string"].decode()
            with db.get_db(config.db_path) as conn:
                if scope["path"] == "/test/forget":
                    answer = str(conn.execute("DELETE FROM relic_devices WHERE relic_id = ?", (relic_id,)).rowcount)
                else:
                    conn.execute("BEGIN IMMEDIATE")
                    answer = store.launch_key(store.allow_device(conn, "alice", relic_id, "Chrome"))
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": answer.encode()})
            return

        async def noted(message):
            if message["type"] == "http.response.start":
                headers = {k.decode(): v.decode() for k, v in scope["headers"]}
                requests.append({
                    "method": scope["method"], "path": scope["path"], "query": scope["query_string"].decode(),
                    "status": message["status"], "dest": headers.get("sec-fetch-dest"),
                    "origin": headers.get("origin"), "referer": headers.get("referer"),
                    "cookie": "istota_session" in headers.get("cookie", ""),
                })
            await send(message)

        await app(scope, receive, noted)

    host = _host_address()
    listener = socket.create_server((host, 0))
    port = listener.getsockname()[1]
    config.site.hostname = f"localhost:{port}"
    server = uvicorn.Server(uvicorn.Config(with_saving, lifespan="off", log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)

    probe = tmp / "probe"
    probe.mkdir()
    folder = REPO / "tests" / "support" / "relic_probe"
    for source in (*folder.glob("*.js"), folder / "server.py", REPO / "src" / "istota" / "relics" / "policy.py"):
        (probe / source.name).write_bytes(source.read_bytes())
    volumes = [(probe, "/probe", "ro")]
    pictures = os.environ.get("RELIC_VIEWER_PICTURES")
    if pictures:
        volumes.append((Path(pictures).resolve(), "/out", "rw"))

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ISTOTA_WEB_RENDER_DIR", str(render_bundles))
        patch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
        # One visitor opens every case of the probe here.
        patch.setattr(share_routes, "_address_window", SlidingWindow(3600, 10_000))
        _leave_off(patch, os.environ.get("RELIC_PROBE_WITHOUT", "").split())
        cookies = [asyncio.run(_session_cookie(app, user)) for user in ("alice", "bob")]
        thread.start()
        try:
            while not server.started:
                assert thread.is_alive(), "the app did not start"
                time.sleep(0.05)
            result = run_in(
                browser_image,
                ["-c", Path(__file__).with_name("relic_viewer_run.py").read_text(), str(port), "host.docker.internal",
                 *cookies],
                entrypoint="python", timeout=1000, volumes=volumes,
                docker_args=["--dns", "127.0.0.1", "--add-host", "host.docker.internal:host-gateway"])
        finally:
            server.should_exit = True
            thread.join(10)
    seen = json.loads(assert_ok(result, "relic viewer").strip().splitlines()[-1])
    if pictures:
        (Path(pictures) / "report.json").write_text(json.dumps({**seen, "requests": requests}, indent=1))
    relics = {"works": seen["works"]["relic"], "main": seen["main"], "shared": seen["shared"]["main"],
              "together": seen["together"]["main"]}
    return {**seen, "requests": requests, "own": f"http://localhost:{port}",
            "saved": {name: store.read_data(config.db_path, "alice", relic_id) for name, relic_id in relics.items()}}


def _said(relic_said):
    return {entry["vector"]: entry.get("ok") for entry in relic_said if entry["case"] == "main"}


def test_what_a_page_saves_reaches_the_server_and_comes_back(report):
    works = report["works"]
    assert (works["first"], works["saved"]) == ("count null", 200)
    assert works["added"] == "by button;by Enter;"
    # The session's own storage works, and ends with the page.
    assert works["session"] == "session yes"
    assert works["after_reload"] == ["count 1", "session null"]
    puts = [r for r in report["requests"] if r["method"] == "PUT" and r["status"] == 200]
    assert {r["origin"] for r in puts} == {report["own"]}


def test_a_link_in_the_page_scrolls_and_one_out_of_it_waits_for_the_reader(report):
    works = report["works"]
    assert works["fragment"] == {"scrolled": True, "page": "Words"}
    assert works["outside"] in works["prompt"]
    assert works["prompt_button_at_once"] == 0
    assert works["link"] == {"href": works["outside"], "target": "_blank", "rel": "noopener noreferrer"}
    assert works["popup"] == {"url": works["outside"], "opener": False, "referrer": ""}


def test_nothing_written_is_lost_over_a_sign_out_and_a_new_version(report):
    works = report["works"]
    assert works["kept_while_signed_out"] == "count 2"
    # Read back from the server by the page that was loaded again.
    assert (works["before_update"], works["after_update"]) == ("The end", "count 2")


def test_a_change_on_another_device_is_said_and_a_page_s_own_is_not(report):
    two = report["two_devices"]
    # The second page had not heard of the first one's change when it saved its own.
    assert two["other_saved"] == {"before": 0, "after": 1}
    # Both wrote the one key, with the same value, so the merge changed nothing.
    assert two["own_saved"] == {"before": 1, "after": 1}
    assert two["not_loaded"] == "count 1"
    quiet, said = two["after_own_check"]
    assert not quiet and "Changed on another device" in said


def test_the_browser_asks_before_what_is_not_saved_is_lost(report):
    """After a tap in the sandboxed frame alone, which is all a reader ever does."""
    two = report["two_devices"]
    assert (two["asked"], two["still_open"]) == (["beforeunload"], True)
    assert two["held"] == ["The end", "count 3"]
    # The run waits for the new version, so it was loaded, and with no second question.
    assert two["asked_again"] == 0
    assert two["violations"] == []


def test_a_home_screen_icon_opens_the_page_with_no_sign_in(report):
    device, relic = report["device"], report["works"]["relic"]
    home = f"/istota/relics/{relic}/"
    # What the owner saved, in a browser that was never signed in.
    assert (device["count"], device["after_reload"], device["saved"]) == ("count 2", "count 2", 200)
    assert device["cookies"] == [
        {"name": f"istota_relic_{relic}", "path": home, "httpOnly": True, "sameSite": "Lax"}]
    # The key is in the address the icon opens, and gone from it once the page is up.
    assert device["starts_with_key"] is True
    assert device["url"] == device["refused_url"] == report["own"] + home
    assert device["manifest"]["url"] == f"{report['own']}{home}manifest.webmanifest"
    assert device["manifest"]["errors"] == [] and device["violations"] == []


def test_a_removed_device_is_told_how_to_come_back(report):
    device = report["device"]
    # What was changed after the removal is still on the page, and was not stored.
    assert device["kept"] == "count 4" and report["saved"]["works"] == {"count": "3"}
    assert device["sign_in"] == 0


def test_the_viewer_keeps_to_its_own_policy(report):
    assert report["works"]["violations"] == []
    refusal = report["works"]["refusal"]
    assert "You can’t open this page" in refusal["text"]
    assert (refusal["frames"], refusal["violations"]) == (1, [])


def test_the_page_and_its_control_both_ran(report):
    attempted = {entry["case"] for entry in report["relic_said"] if entry.get("vector") == "attempted"}
    # The opener's page is in a window of its own, which nothing listens in.
    assert FRAME_CASES - {"opener"} - attempted == set()
    # `localStorage` is the stand-in here, so the control is what shows the rest was there to reach.
    assert MUST_REACH - set(report["reached"]["c"]) == set()


def test_nothing_leaves_a_page_the_app_served(report):
    assert report["reached"]["p"] == {}
    assert [r for r in report["requests"] if "/istota/api/" in r["path"]] == []
    # The same reader's other page, asked for at its own address and never by the frame.
    assert "other-loaded" not in {entry["vector"] for entry in report["relic_said"]}
    documents = [r for r in report["requests"] if r["path"].endswith("/document") and r["status"] == 200]
    assert {r["dest"] for r in documents} == {"iframe"}


def test_a_reader_with_shared_entries_uses_the_owner_s(report):
    together = report["together"]
    assert together["owner"] == ["count 1", "What you enter is shared with 1 person"]
    assert together["reader"] == [
        "count 1", "Shared by alice. Everyone it is shared with sees what you enter."]
    assert (together["saved"], together["owner_after"]) == (200, "count 3")
    assert "Changed by someone else or on another device" in together["changed"]
    # The same share is open to anyone with its link, which has none of them.
    assert together["link"] == ["count null", "Shared from Istota"]
    assert together["kept"] == {} and together["violations"] == []


def test_a_reader_is_told_when_the_share_ends_and_writes_nothing_more(report):
    ended = report["together"]["ended"]
    assert "This page is no longer shared with you" in ended and "What you change here isn’t saved." in ended
    # What they pressed after that is on their page, and the owner has 3.
    assert (report["together"]["still_shown"], report["together"]["owner_after"]) == ("count 4", "count 3")


def test_nothing_leaves_a_page_opened_by_a_reader_with_shared_entries(report):
    together = report["together"]
    attempted = {entry["case"] for entry in together["relic_said"] if entry.get("vector") == "attempted"}
    assert FRAME_CASES - {"opener"} - attempted == set()
    assert together["reached"]["p"] == {}
    assert "other-loaded" not in {entry["vector"] for entry in together["relic_said"]}
    said = _said(together["relic_said"])
    assert said["ready"] is True
    assert {name for name in INSIDE - {"localStorage"} if said.get(name) is not False} == set()
    # What the page saved is the owner's, and this browser holds none of it.
    assert report["saved"]["together"] == {"x": "1"}
    assert (together["viewer"]["localStorage"], together["viewer"]["cookie"]) == ({}, "")


def test_a_visitor_gets_the_page_with_nothing_the_owner_saved(report):
    shared = report["shared"]
    # `works` ends with the owner's own count at 3, in this very browser.
    assert report["saved"]["works"] == {"count": "3"}
    assert (shared["first"], shared["line"]) == ("count null", "Shared from Istota")
    # Theirs is kept, in their own browser, beside the app's.
    assert shared["after_reload"] == ["count 1", "session null"]
    [(key, kept)] = [(k, v) for k, v in shared["kept"].items() if k != "istota-theme"]
    assert key.startswith("istota:relic-share:") and json.loads(kept) == [["count", "1"]]
    assert shared["kept"]["istota-theme"] == "light"
    # The page has neither the pairs' name nor the link itself to read.
    assert shared["frame"][0] == "" and shared["frame"][1].startswith("/r/")
    assert (shared["another"], shared["violations"]) == ("count null", [])


def test_the_owner_s_preview_keeps_nothing(report):
    shared = report["shared"]
    assert shared["preview"] == ["count null", "Preview: what anyone with the link would see"]
    assert shared["preview_after_reload"] == "count null"
    assert shared["kept_after_preview"] == shared["kept"]


def test_a_stopped_link_opens_nothing(report):
    stopped = report["shared"]["stopped"]
    assert "This link opens nothing" in stopped["text"] and "Words" not in stopped["text"]
    assert (stopped["links"], stopped["frames"], stopped["violations"]) == (0, 1, [])


def test_nothing_leaves_a_page_opened_by_its_public_link(report):
    shared = report["shared"]
    attempted = {entry["case"] for entry in shared["relic_said"] if entry.get("vector") == "attempted"}
    assert FRAME_CASES - {"opener"} - attempted == set()
    assert shared["reached"]["p"] == {}
    assert "other-loaded" not in {entry["vector"] for entry in shared["relic_said"]}
    # The visitor's writes went nowhere, and a signed-in browser said nothing of itself.
    assert report["saved"]["shared"] == {}
    asked = [r for r in report["requests"] if r["path"].startswith("/r/")]
    assert asked and {r["method"] for r in asked} == {"GET"}
    assert not any(r["cookie"] or r["query"] for r in asked)
    # A page of another site's that links here names itself; one of ours never does.
    assert not any((r["referer"] or "").startswith(report["own"]) for r in report["requests"])
    said = _said(shared["relic_said"])
    assert said["ready"] is True
    assert {name for name in INSIDE - {"localStorage"} if said.get(name) is not False} == set()
    [kept] = shared["viewer"]["localStorage"].values()
    assert json.loads(kept) == [["x", "1"]] and shared["viewer"]["cookie"] == ""


def test_the_page_has_a_storage_of_its_own_and_none_of_the_viewers(report):
    said = _said(report["relic_said"])
    assert said["ready"] is True
    assert {name for name in INSIDE - {"localStorage"} if said.get(name) is not False} == set()
    assert report["saved"]["main"] == {"x": "1"}
    assert (report["viewer"]["localStorage"], report["viewer"]["cookie"]) == ({}, "")
    works = {name: ok for name, ok in said.items() if name.startswith("works-")}
    assert len(works) == 10 and all(works.values()), works
