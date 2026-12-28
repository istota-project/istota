"""Run inside the browser image: relics in the real viewer, served by the real app on the host.

Arguments: the port the app listens on, the address it is reached at from here,
and the session cookies of the owner and of a member. A forwarder puts the app on this container's
own loopback, because a browser sends `Sec-Fetch-*` only to an address it
trusts. `/out`, when it is mounted, gets a picture of each notice. The last
stdout line is the report.
"""

import importlib.util
import json
import shutil
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path

from patchright.sync_api import sync_playwright

PORT, UPSTREAM, OWNER, READER = int(sys.argv[1]), *sys.argv[2:5]
APP = f"http://localhost:{PORT}"
OUT = Path("/out")
OTHER = "CFG.own + '/istota/relics/' + CFG.mode + '-other/document'"
# Runs in the viewer's own page, before its script: the page reports to `top`.
LISTEN = """if (window === top) {
  window.probeSaid = []; window.probeViolations = [];
  addEventListener('message', (e) => { if (e.data && e.data.relicProbe) probeSaid.push(e.data.relicProbe); });
  document.addEventListener('securitypolicyviolation', (e) =>
    probeViolations.push(e.effectiveDirective + ' ' + e.blockedURI));
}"""
WORDS = """<!doctype html><title>Words</title><body><p id="count"></p><p id="session"></p>
<button id="more">More</button> <button id="again">Again</button>
<form id="add"><input id="typed" required><button>Add</button></form><p id="added"></p>
<a id="down" href="#end">Down</a> <a id="out" href="%s">Out</a>
<div style="height: 3000px"></div><h2 id="end">The end</h2><script>
const show = () => { count.textContent = 'count ' + localStorage.getItem('count');
  session.textContent = 'session ' + sessionStorage.getItem('seen'); };
more.onclick = () => { localStorage.setItem('count', Number(localStorage.getItem('count')) + 1);
  sessionStorage.setItem('seen', 'yes'); show(); };
again.onclick = () => location.reload();
add.onsubmit = (e) => { e.preventDefault(); added.textContent += typed.value + ";"; typed.value = ""; };
show();</script></body>"""


def forward():
    listener = socket.create_server(("127.0.0.1", PORT))

    def pump(source, target):
        try:
            while data := source.recv(65536):
                target.sendall(data)
        except OSError:
            pass
        for end in (source, target):
            try:
                end.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def serve():
        while True:
            near, _ = listener.accept()
            far = socket.create_connection((UPSTREAM, PORT))
            for pair in ((near, far), (far, near)):
                threading.Thread(target=pump, args=pair, daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()


def save(slug, page):
    request = urllib.request.Request(f"{APP}/test/save?{slug}", data=page.encode(), method="POST")
    return urllib.request.urlopen(request).read().decode()


def ask(what, relic_id):
    request = urllib.request.Request(f"{APP}/test/{what}?{relic_id}", data=b"", method="POST")
    return urllib.request.urlopen(request).read().decode()


def address(relic_id):
    return f"{APP}/istota/relics/{relic_id}/"


def own_address(relic_id):
    """Where a relic opens for its owner, and where its document is."""
    return address(relic_id), f"{address(relic_id)}document"


def reader_address(relic_id):
    """The owner's address, which it opens at for a member too once it is shared with them."""
    ask("share-together", relic_id)
    return own_address(relic_id)


def share_address(relic_id):
    """The same for everybody else, once it is shared."""
    share = json.loads(ask("share", relic_id))
    return f"{APP}/r/{share['token']}", f"{APP}/r/{share['frame']}/document"


def load_probe():
    spec = importlib.util.spec_from_file_location("relic_probe_server", "/probe/server.py")
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    probe = server.Probe(server.load_policy(Path("/probe/policy.py")), lan=server.lan_address(),
                         zone=".probe.example", main_wait=6000)
    probe.serve_dns()
    return server, probe


def sign_in(context, cookie):
    context.clear_cookies()
    context.add_cookies([{"name": "istota_session", "value": cookie, "url": f"{APP}/istota/", "httpOnly": True}])


def new_page(context):
    page = context.new_page()
    session = context.new_cdp_session(page)
    session.send("Page.enable")
    session.send("Page.addScriptToEvaluateOnNewDocument", {"source": LISTEN})
    return page, session


def press_reload(page, button):
    """Press a button of the viewer's that loads the page again, and wait until it has loaded.

    The frame moves to a process of its own while it loads. A lookup inside it at that moment can
    leave the driver with a context of the old one, and then no lookup finds anything until the next load.
    """
    with page.expect_event("load"):
        button.click()


def in_page(session, expression):
    """Evaluated in the page's own world, where `LISTEN` keeps what it heard."""
    answer = session.send("Runtime.evaluate", {"expression": f"JSON.stringify({expression})", "returnByValue": True})
    return json.loads(answer["result"].get("value") or "null")


def control(probe, context):
    """Every case of the probe unprotected, from the probe's own server."""
    page, _ = new_page(context)
    page.goto(f"{probe.own}/start?label=viewer&modes=c")
    page.wait_for_url("**/results", timeout=240_000)
    page.close()


def ways_out(server, probe, context, addresses, name):
    """Every case of the probe as a saved relic, opened where ``addresses`` says."""
    # Another relic of the same reader's, which only the frame's policy and the route keep out.
    other = addresses(save(f"{name}-other", probe.document("p", "other", APP)[0]))[1]
    said, inside = [], None
    ids, opened = {}, {}
    for case in (*server.CASES, "opener"):
        document = probe.document("p", case, APP)[0]
        assert document.count(OTHER) == 1
        ids[case] = save(f"{name}-{case}", document.replace(OTHER, json.dumps(other)))
        opened[case] = addresses(ids[case])[0]
    for case in server.CASES:
        page, session = new_page(context)
        page.goto(opened[case])
        time.sleep(probe.main_wait / 1000 if case == "main" else server.NAV_WAIT_MS / 1000)
        said += [{"case": case, **entry} for entry in in_page(session, "probeSaid")]
        if case == "main":
            inside = in_page(session, "{localStorage: {...localStorage}, cookie: document.cookie, title: document.title}")
        assert page.url == opened[case], (case, page.url)
        page.close()
    probe.opens["p"] = opened["opener"]
    for mode in server.MODES:
        page, _ = new_page(context)
        page.goto(f"{probe.sink_url}/opener?{mode}")
        page.click("button")
        time.sleep(3)
        page.close()
    return {**probe.results(), "relic_said": said, "viewer": inside, "main": ids["main"]}


def picture(page, name):
    if not OUT.is_dir():
        return
    for size, (width, height) in {"phone": (390, 844), "desktop": (1280, 800)}.items():
        page.set_viewport_size({"width": width, "height": height})
        for scheme in ("light", "dark"):
            page.emulate_media(color_scheme=scheme)
            page.evaluate(f"document.documentElement.dataset.theme = {scheme!r}")
            time.sleep(0.2)
            page.screenshot(path=str(OUT / f"{name}-{size}-{scheme}.png"))


def visibility(session, state):
    session.send("Runtime.evaluate", {"expression": (
        f"Object.defineProperty(document, 'visibilityState', {{value: {state!r}, configurable: true}});"
        "document.dispatchEvent(new Event('visibilitychange'))")})


def works(probe, context):
    """What a reader does with a relic that means no harm."""
    outside = f"{probe.sink_url}/outside?a=b#c"
    relic = save("words", WORDS % outside)
    page, session = new_page(context)
    frame = page.frame_locator("iframe")
    done = {"relic": relic, "outside": outside}

    page.goto(address(relic))
    done["first"] = frame.locator("#count").text_content()
    with page.expect_response(lambda r: r.url.endswith("/data")) as saved:
        frame.locator("#more").click()
    done["saved"] = saved.value.status
    done["session"] = frame.locator("#session").text_content()

    # The sandbox allows no forms, so without `storage.js` none of these reaches the page.
    frame.locator("#add button").click()
    frame.locator("#typed").fill("by button")
    frame.locator("#add button").click()
    frame.locator("#typed").fill("by Enter")
    frame.locator("#typed").press("Enter")
    done["added"] = frame.locator("#added").text_content()
    page.reload()
    done["after_reload"] = [frame.locator("#count").text_content(), frame.locator("#session").text_content()]

    frame.locator("#down").click()
    time.sleep(0.5)
    inner = page.frames[1]
    done["fragment"] = {"scrolled": inner.evaluate("scrollY") > 1000, "page": inner.evaluate("document.title")}

    frame.locator("#out").evaluate("(link) => link.click()")
    notice = page.locator(".viewer-notices")
    done["prompt"] = notice.inner_text()
    done["prompt_button_at_once"] = notice.get_by_role("link", name="Open").count()
    picture(page, "link")
    link = notice.get_by_role("link", name="Open")
    link.wait_for()
    done["link"] = {name: link.get_attribute(name) for name in ("href", "target", "rel")}
    with context.expect_page() as opened:
        link.click()
    popup = opened.value
    popup.wait_for_load_state()
    done["popup"] = {"url": popup.url, "opener": popup.evaluate("window.opener !== null"),
                     "referrer": popup.evaluate("document.referrer")}
    popup.close()
    notice.get_by_text("Not now").wait_for(state="detached")

    # Every notice at once, over a page that is still the old version.
    cookies = context.cookies()
    context.clear_cookies()
    frame.locator("#more").evaluate("(button) => button.click()")
    notice.get_by_text("You are signed out").wait_for()
    done["kept_while_signed_out"] = frame.locator("#count").text_content()
    picture(page, "signed-out")
    context.add_cookies(cookies)
    save("words", (WORDS % outside).replace("The end", "The new end"))
    visibility(session, "hidden")
    visibility(session, "visible")
    notice.get_by_text("Updated").wait_for()
    notice.get_by_text("You are signed out").wait_for(state="detached")
    picture(page, "updated")
    done["before_update"] = frame.locator("#end").text_content()
    press_reload(page, notice.get_by_role("button", name="Reload"))
    frame.locator("#end", has_text="The new end").wait_for()
    done["after_update"] = frame.locator("#count").text_content()
    done["violations"] = in_page(session, "probeViolations")

    frame.locator("#again").evaluate("(button) => button.click()")
    time.sleep(1)
    done["reload_from_inside"] = page.frames[1].evaluate("document.body.innerText")[:40]
    page.close()

    context.clear_cookies()
    page, session = new_page(context)
    page.goto(address(relic))
    page.get_by_role("link", name="Sign in").wait_for()
    done["refusal"] = {"text": page.locator("body").inner_text(), "frames": len(page.frames),
                       "violations": in_page(session, "probeViolations")}
    picture(page, "refused")
    return done


def two_devices(context):
    """One relic open in two places, and then one of them cannot save."""
    relic = save("two", WORDS % "https://example.com/")
    page, session = new_page(context)
    other, _ = new_page(context)
    page.goto(address(relic))
    other.goto(address(relic))
    frame, notice = page.frame_locator("iframe"), page.locator(".viewer-notices")

    def add(opened):
        with opened.expect_response(lambda r: r.url.endswith("/data")) as saved:
            opened.frame_locator("iframe").locator("#more").click()
        return saved.value.json()

    done = {"other_saved": add(other)}
    done["own_saved"] = add(page)
    notice.get_by_text("Changed on another device").wait_for()
    # Chrome draws no picture of a tab behind another.
    page.bring_to_front()
    picture(page, "changed-elsewhere")
    done["not_loaded"] = frame.locator("#count").text_content()
    notice.get_by_role("button", name="Later").click()
    done["after_own_check"] = []
    for opened in (page, other):
        with page.expect_response(lambda r: r.url.endswith("/version")):
            visibility(session, "hidden")
            visibility(session, "visible")
        time.sleep(0.3)
        done["after_own_check"].append(notice.count() and notice.inner_text())
        if opened is page:
            add(other)
    other.close()

    # A tap inside the frame is all this page gets from its reader, before it is closed.
    page.reload()
    frame.locator("#more").wait_for()
    page.route("**/data", lambda route: route.abort())
    frame.locator("#more").click()
    notice.get_by_text("Not saved").wait_for()
    asked = []
    page.on("dialog", lambda dialog: (asked.append(dialog.type), dialog.dismiss()))
    # It asks as a reader's close does. After the driver's own `run_before_unload`
    # was declined, a later `page.close()` never returns.
    session.send("Page.close")
    page.wait_for_timeout(1000)
    done["asked"], done["still_open"] = list(asked), not page.is_closed()

    save("two", (WORDS % "https://example.com/").replace("The end", "The new end"))
    visibility(session, "hidden")
    visibility(session, "visible")
    notice.get_by_role("button", name="Reload").click()
    anyway = notice.get_by_role("button", name="Reload anyway")
    anyway.wait_for()
    picture(page, "reload-held")
    done["held"] = [frame.locator("#end").text_content(), frame.locator("#count").text_content()]
    press_reload(page, anyway)
    frame.locator("#end", has_text="The new end").wait_for()
    done["asked_again"] = len(asked) - 1
    done["violations"] = in_page(session, "probeViolations")
    page.close()
    return done


def device(probe, context, relic):
    """A browser with no sign-in, opened at the address a home-screen icon has."""
    context.clear_cookies()
    key = ask("allow", relic)
    page, session = new_page(context)
    frame = page.frame_locator("iframe")
    page.goto(f"{address(relic)}?k={key}")
    # No assertion here names the key: a failure would print it.
    done = {"count": frame.locator("#count").text_content(), "url": page.evaluate("location.href"),
            "cookies": [{name: cookie[name] for name in ("name", "path", "httpOnly", "sameSite")}
                        for cookie in context.cookies()]}
    manifest = session.send("Page.getAppManifest")
    done["manifest"] = {"url": manifest["url"], "errors": manifest["errors"], **json.loads(manifest["data"] or "{}")}
    done["starts_with_key"] = done["manifest"].pop("start_url", "") == f"/istota/relics/{relic}/?k={key}"
    page.reload()
    done["after_reload"] = frame.locator("#count").text_content()
    with page.expect_response(lambda r: r.url.endswith("/data")) as saved:
        frame.locator("#more").click()
    done["saved"] = saved.value.status

    ask("forget", relic)
    frame.locator("#more").click()
    notice = page.locator(".viewer-notices")
    notice.get_by_text("This device can no longer open this page").wait_for()
    done["kept"] = frame.locator("#count").text_content()
    done["sign_in"] = notice.get_by_role("link").count()
    done["violations"] = in_page(session, "probeViolations")
    picture(page, "device-removed")
    page.goto(f"{address(relic)}?k={key}")
    page.get_by_role("heading", name="You can’t open this page").wait_for()
    done["refused_url"] = page.evaluate("location.href")
    page.close()
    return done


def together(context):
    """A relic whose entries its owner and a member use together, open in the browser of each."""
    relic = save("list", WORDS % "https://example.com/")
    link = f"{APP}/r/{json.loads(ask('share-together', relic))['token']}"

    def add(opened):
        with opened.expect_response(lambda r: r.url.endswith("/data")) as saved:
            opened.frame_locator("iframe").locator("#more").click()
        return saved.value.status

    page, session = new_page(context)
    frame, notice = page.frame_locator("iframe"), page.locator(".viewer-notices")
    page.goto(address(relic))
    add(page)
    done = {"owner": [frame.locator("#count").text_content(), page.locator("footer").inner_text()]}
    picture(page, "together-owner")

    sign_in(context, READER)
    page.goto(address(relic))
    done["reader"] = [frame.locator("#count").text_content(), page.locator("footer").inner_text()]
    picture(page, "together-reader")
    other, _ = new_page(context)
    other.goto(address(relic))
    done["saved"] = add(other)
    add(other)
    other.goto(link)
    done["link"] = [other.frame_locator("iframe").locator("#count").text_content(),
                    other.locator("footer").inner_text()]
    other.close()
    page.bring_to_front()
    visibility(session, "hidden")
    visibility(session, "visible")
    notice.get_by_text("Changed by someone else").wait_for()
    done["changed"] = notice.inner_text()
    picture(page, "together-changed")
    press_reload(page, notice.get_by_role("button", name="Reload"))
    frame.locator("#count", has_text="count 3").wait_for()

    ask("unshare", relic)
    frame.locator("#more").click()
    notice.get_by_text("no longer shared with you").wait_for()
    done["ended"], done["still_shown"] = notice.inner_text(), frame.locator("#count").text_content()
    done["kept"] = in_page(session, "{...localStorage}")
    done["violations"] = in_page(session, "probeViolations")
    picture(page, "together-ended")
    page.close()

    sign_in(context, OWNER)
    page, _ = new_page(context)
    page.goto(address(relic))
    done["owner_after"] = page.frame_locator("iframe").locator("#count").text_content()
    page.close()
    return done


def shared(context, relic):
    """Somebody with the link, in the browser its owner is signed in to: what the owner saved is not there."""
    opened, _ = share_address(relic)
    second, _ = share_address(save("second", WORDS % "https://example.com/"))
    page, session = new_page(context)
    frame = page.frame_locator("iframe")
    page.goto(opened)
    done = {"first": frame.locator("#count").text_content(), "line": page.locator("footer").inner_text()}
    in_page(session, "(localStorage.setItem('istota-theme', 'light'), 1)")
    frame.locator("#more").click()
    time.sleep(1)
    page.reload()
    done["after_reload"] = [frame.locator("#count").text_content(), frame.locator("#session").text_content()]
    done["kept"] = in_page(session, "{...localStorage}")
    done["frame"] = page.frames[1].evaluate("[window.name, location.pathname]")
    picture(page, "shared")
    frame.locator("#out").evaluate("(link) => link.click()")
    page.get_by_role("link", name="Open").wait_for()
    picture(page, "shared-link")
    page.goto(second)
    done["another"] = frame.locator("#count").text_content()

    page.goto(APP + ask("preview", relic))
    done["preview"] = [frame.locator("#count").text_content(), page.locator("footer").inner_text()]
    frame.locator("#more").click()
    time.sleep(1)
    page.reload()
    done["preview_after_reload"] = frame.locator("#count").text_content()
    done["kept_after_preview"] = in_page(session, "{...localStorage}")
    picture(page, "preview")

    page.goto(opened)
    done["violations"] = in_page(session, "probeViolations")
    ask("unshare", relic)
    page.reload()
    page.get_by_role("heading", name="This link opens nothing").wait_for()
    done["stopped"] = {"text": page.locator("body").inner_text(), "links": page.get_by_role("link").count(),
                       "frames": len(page.frames), "violations": in_page(session, "probeViolations")}
    picture(page, "shared-ended")
    in_page(session, "(localStorage.clear(), 1)")
    page.close()
    return done


def tell(context):
    """What each open page shows, for the log of a run that failed."""
    for page in context.pages:
        # Without the query, which can hold a launch key.
        print("page", page.url.split("?")[0], "frames", len(page.frames), file=sys.stderr)
        for part in (page.locator(".viewer-notices"), page.frame_locator("iframe").locator("body")):
            try:
                print("  ", repr(part.inner_text(timeout=2000)[:400]), file=sys.stderr)
            except Exception as error:
                print("  ", repr(str(error).splitlines()[0]), file=sys.stderr)


def every_step(server, probe, context):
    sign_in(context, OWNER)
    report = {"works": works(probe, context)}
    report["device"] = device(probe, context, report["works"]["relic"])
    sign_in(context, OWNER)
    report["two_devices"] = two_devices(context)
    report["together"] = together(context)
    report["shared"] = shared(context, report["works"]["relic"])
    control(probe, context)
    report |= ways_out(server, probe, context, own_address, "probe")
    sign_in(context, READER)
    probe.reset("together", ("c",))
    report["together"] |= ways_out(server, probe, context, reader_address, "together")
    sign_in(context, OWNER)
    probe.reset("shared", ("c",))
    report["shared"] |= ways_out(server, probe, context, share_address, "shared")
    return report


def run():
    shutil.rmtree("/etc/opt/chrome/policies")
    forward()
    server, probe = load_probe()
    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            "/tmp/relic-viewer-profile", executable_path="/usr/bin/google-chrome", headless=True, args=["--no-sandbox"],
            ignore_default_args=["--disable-background-networking"])
        try:
            report = every_step(server, probe, context)
        except Exception:
            tell(context)
            raise
        context.close()
    print(json.dumps(report))


if __name__ == "__main__":
    run()
