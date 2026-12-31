# Bot Detection Research & Evasion Notes

Reference document for anti-detection work on the stealth browser container.

## Current Status (2026-02-24)

### deviceandbrowserinfo.com/are_you_a_bot — 20/20 PASS

All 20 fingerprinting tests pass. `isBot: false`.

| Test | Status |
|------|--------|
| hasBotUserAgent | PASS |
| hasWebdriverTrue | PASS |
| hasWebdriverInFrameTrue | PASS |
| isPlaywright | PASS |
| hasInconsistentChromeObject | PASS |
| isPhantom | PASS |
| isNightmare | PASS |
| isSequentum | PASS |
| isSeleniumChromeDefault | PASS |
| isHeadlessChrome | PASS |
| isWebGLInconsistent | PASS |
| isAutomatedWithCDP | PASS |
| isAutomatedWithCDPInWebWorker | PASS |
| hasInconsistentClientHints | PASS |
| hasInconsistentGPUFeatures | PASS |
| isIframeOverridden | PASS |
| hasInconsistentWorkerValues | PASS |
| hasHighHardwareConcurrency | PASS |
| hasHeadlessChromeDefaultScreenResolution | PASS |
| hasSuspiciousWeakSignals | PASS |

### pixelscan.net/bot-check — PASS (Human Detected)

Previously flagged 7 navigator properties as spoofed via property descriptor detection. All resolved by removing JS overrides in favor of native Chrome values.

### bot.sannysoft.com — one failure

Everything passes except the WebGL renderer, which names SwiftShader. That is a decision: see [Software renderer](#software-renderer-staying-on-swiftshader).

## Working Configuration

- **Patchright 1.50.0** — avoids `Runtime.enable` at CDP protocol level. It joins a running Chrome with `connect_over_cdp` and stays connected across navigations
- **Real Google Chrome** — genuine TLS fingerprint (JA3/JA4). `chrome.py` starts `google-chrome-stable` as a subprocess with `--remote-debugging-port`; Patchright does not launch it
- **Headed on an Xvfb display** — started without `--headless`, which avoids all headless detection
- **No viewport emulation** — pages in the profile's own context have the size of Chrome's window. A context opened for a named VPN exit passes `no_viewport=True`, without which Playwright would emulate 1280x720
- **No CDP locale override** — no page that opens a site is given a `locale`, to avoid `Emulation.setLocaleOverride` (causes worker language inconsistency). System locale set via container `LANG=en_US.UTF-8` + Chrome `--lang=en-US,en` flag
- **No CDP timezone override** — nor a `timezone_id`, to avoid `Emulation.setTimezoneOverride`. Timezone set natively via `ENV TZ=Europe/Berlin` in Dockerfile. `document_render.py` sets both, for Istota's own documents only
- **OS-level input via xdotool** — mouse, keyboard and scrolling use `xdotool` (X11 events) instead of CDP `Input.dispatchMouseEvent`. X11 events are indistinguishable from real hardware input, defeating DataDome's screenX/pageX coordinate leak detection. A selector `click` or `fill` that cannot take the X11 path falls back to `page.click` or `page.fill`, and its result says so in `path`
- **Native navigator properties** — no JS overrides for webdriver, plugins, mimeTypes, languages, platform, hardwareConcurrency, deviceMemory. All use Chrome's native values to avoid property descriptor detection
- **No scripts injected into pages** — see [No stealth script](#no-stealth-script)
- **Navigation by keyboard** — with two exceptions, see [Cloudflare Challenge](#cloudflare-challenge-economistcom--fixed)
- **Patchright source patches** (applied in Dockerfile):
  - `crPage.js`: renamed `injected-playwright-init-script-` → `x-init-` (removes "playwright" from injected `<script>` class names)
  - `crPage.js`: renamed `__playwright_utility_world__` → `__chrome_utility_world__` (removes "playwright" from CDP world name)

## Chrome Launch Flags

```
--disable-blink-features=AutomationControlled   # Native webdriver=false
--lang=en-US,en                                  # Native navigator.languages
--window-size=1440,900                           # Match Xvfb display size
--window-position=0,0
--enable-unsafe-swiftshader / --use-gl=swiftshader / --enable-webgl
--enable-features=SharedArrayBuffer
--disable-features=DnsOverHttps                  # Use Docker DNS, not hardcoded DoH
--disable-client-side-phishing-detection         # Reduce background network requests
--disable-component-update                       # Reduce background network requests
```

These are the flags that bear on detection. `launch_chrome` in `chrome.py` has the full list, with the profile, the debugging port, the egress proxy, the memory limits and the flags that suppress dialogs. Chrome's own log is off unless `CHROME_LOG_STDERR` is set.

Note: `AsyncDns` is intentionally left enabled. Chrome's async DNS resolver is non-blocking and reads Docker's `127.0.0.11` from `/etc/resolv.conf`. Disabling it forces synchronous `getaddrinfo()` with a limited thread pool, causing address bar DNS hangs when background queries (prediction, Safe Browsing) occupy all threads.

## Key Fixes

### Pixelscan Navigator Property Descriptor Detection — Fixed

Pixelscan inspects property descriptors via `Object.getOwnPropertyDescriptor` to detect non-native getters set via `Object.defineProperty`. Removed all JS overrides for navigator properties, relying on native Chrome values:

- **webdriver** — Patchright (avoids `Runtime.enable`) + `--disable-blink-features=AutomationControlled`
- **plugins/mimeTypes** — Real Google Chrome in headed mode has 5 PDF plugins built-in
- **languages** — `--lang=en-US,en` flag + container `LANG=en_US.UTF-8` (not Patchright `locale` which uses CDP emulation)
- **platform** — Native `Linux x86_64`, which Chrome reports on arm64 too. The image builds for the host's architecture, and on arm64 the only difference is the high-entropy `architecture` client hint, which reads `arm`
- **hardwareConcurrency** — Native host CPU count
- **deviceMemory** — Native host RAM bucket (>=8GB hosts report 8)

Navigator properties are consistent between main context and workers without any JS overrides.

### Worker Language Inconsistency — Fixed

Patchright's `locale="en-US"` uses CDP `Emulation.setLocaleOverride` which only affects the main page. Workers don't receive CDP emulation, so they used the `--lang` flag values, causing `navigator.languages` to differ between contexts (`["en-US"]` vs `["en-US", "en"]`). Fix: removed `locale` param, set container system locale to `en_US.UTF-8`, rely on `--lang=en-US,en` for consistent native values everywhere.

### isPlaywright — Fixed

Two issues layered on top of each other:

1. **Injected `<script>` DOM elements**: Patchright injects any init scripts it is given as `<script class="injected-playwright-init-script-{hex}">` elements. Detection scripts run before Patchright's `DOMContentLoaded` cleanup. **Fix:** Patched Patchright source to rename the class prefix.

2. **`Object.defineProperty` traps created detectable own properties**: Detection checks `"__pwInitScripts" in window`, not the value — any own property triggers detection. **Fix:** Removed traps, leaving only `delete`. With Patchright 1.50.0's route-based injection, these globals are never set in the main world.

## No stealth script

Pages see Chrome's native values. An unpacked extension used to carry `stealth.js` (WebGL, screen, codec, worker and other overrides) and `autoconsent.js` (cookie banners). It was removed on 2026-12-23 because it was not running: branded Chrome dropped `--load-extension` in 137, and its log says `--disable-extensions-except is not allowed in Google Chrome, ignoring`.

Measured on 158.0.8127.107 with the extension and without it, two runs each on fresh profiles:

- A 46-part fingerprint read from the page's own context (native descriptors, WebGL, screen, codecs, canvas, audio, fonts, workers) was identical, apart from the measured connection speed. Injecting `stealth.js` by hand changed 12 parts, so the comparison would have seen it running.
- `test_bot_detection.py` 21/21, `test_nytimes.py` 7/7, deviceandbrowserinfo, Sannysoft and CreepJS gave the same results.
- The Cloudflare interstitial cleared after a press every time, and in 3 of 3 runs on the deployment's network with the extension gone. The Turnstile demo issued a token, and reCAPTCHA v3's demo scored 0.9, each in every run.

Do not bring the script back to hide SwiftShader, which Sannysoft marks as failed, without measuring it. Its overrides are visible: `screen` and the image getters are plainly not native, a worker's patched `getParameter` shows its source, and `naturalWidth` on a broken image recursed until it threw.

Nothing dismisses cookie banners now. Nothing did before the removal either.

## Software renderer: staying on SwiftShader

Decided 2026-12-23 (#1417). The container has no GPU, so Chrome draws in software, and pages can read which renderer it uses. SwiftShader's name fails Sannysoft's renderer check. Mesa's `llvmpipe`, already in the image, passes it. We keep SwiftShader because Mesa got through no captcha that SwiftShader did not, and it uses more CPU on ordinary pages.

Tested on Chrome 158.0.8127.107 (amd64) on the deployment's network, in temporary containers. Each Cloudflare run and each round of sites had a fresh profile, and every run read the renderer back.

| Test | SwiftShader | Mesa |
|---|---|---|
| Cloudflare interstitial, after a press | 5 of 5 | 5 of 5 |
| Turnstile demo | token, 2 of 2 | token, 2 of 2 |
| reCAPTCHA v3 demo score | 0.9 twice | 0.9 twice |
| `test_bot_detection.py` | 21/21 twice | 21/21 twice |
| `test_nytimes.py` | 7/7 twice | 7/7 twice |
| deviceandbrowserinfo | human | human |
| Sannysoft | renderer fails | all pass |
| CreepJS "like headless" (lower is better) | 50% | 44% |
| CPU per Cloudflare run | 11.9 s | 17.9 s |
| CPU, news, shop and map pages | 5 to 20 s | 7 to 25 s |
| WebGL aquarium demo | 12 fps, 194 s CPU | 32 fps, 80 s CPU |

Mesa took about 10 to 50% more CPU on ordinary pages, with no clear difference in load time. It was much faster on heavy 3D. Everything except Sannysoft already passed on SwiftShader, so this test could show harm but had little room to show a benefit.

**When to look again:** if Cloudflare stops clearing 158, or the pin has to move. Chrome 159 on Mesa was not tested. To try Mesa, replace `--use-gl=swiftshader` and `--enable-unsafe-swiftshader` in `chrome.py` with `--use-gl=angle --use-angle=gl --ignore-gpu-blocklist`. Whether all three are needed was not tested.

**Also ruled out:** having Mesa report a real GPU's name (`force_gl_renderer` in `drirc`). It passes Sannysoft, but a site can check the name against other details, such as the OpenGL version. Passing a real GPU through to the virtual machine is not viable for this deployment.

## Fonts: the ones Debian's desktop installs

From about 2026-12-30 Cloudflare turned the container away. The press landed on the checkbox, the page said it was verifying, and the challenge was served again. The cause was the image's fonts. They were the list `patchright install-deps` installs, which is Playwright's and nearly the same on every Debian and Ubuntu it supports, so any stock Playwright container has them.

Measured 2026-12-31 on an arm64 Mac, Chrome 158.0.8127.107, `nopecha.com/demo/cloudflare`, a fresh profile per run. "Pressed by the container" is `scripts/bump-chrome.sh --check`, or the same `/browse` call, on the shipped setup with only the fonts changed. "By hand" is a person at the console, with Patchright not connected and few launch flags; some of those containers also had a desktop or a sound device.

| Fonts | Pressed by the container | By hand |
|---|---|---|
| Playwright's list | 0 of 4 | 0 of 3 |
| DejaVu and Liberation only | 3 of 3 | 3 of 3 |
| Debian's GNOME desktop (shipped) | 3 of 3 | not tested |

With Playwright's list, each of these was changed, alone or with others, and the page still failed: Chrome 159, the code from before 2026-12-24, Patchright never connected, a person doing the press, Mesa for SwiftShader, few launch flags with no egress proxy and no Chrome policy, IPv6, a window manager, a sound device. Chrome 158 in an ordinary Debian desktop VM cleared.

The same day on an amd64 server, pressed by the container: Playwright's list cleared 0 of 4, the shipped set 3 of 3.

Which of the fonts matters was not tested. That Cloudflare links this mix to automated browsers is a guess. The list had been the same since September at the latest and the page cleared with it on 2026-12-26, so the change was probably on Cloudflare's side.

**Keep the set a real desktop's.** A mix of our own is rare, and rare is what gives a browser away. Korean, Thai and Hindi have no font now and show as empty boxes in a screenshot; the text a page returns is not affected. A default Debian desktop has the same gaps. `tests/test_chrome_pin.py` keeps the packages only Playwright's list has out of the image.

## Container Configuration

- **Base:** `python:3.12-slim-trixie` with real `google-chrome-stable`
- **User:** Non-root `browser` user (entrypoint drops from root via `setpriv`), with Chrome's own sandbox on, so no `--no-sandbox` infobar
- **Display:** Xvfb 1440x900, x11vnc, noVNC on port 6080. Each x11vnc also listens on a Unix socket, `/run/istota-browser-console/<sha256(user)[:32]>.sock` (`-unixsock`), which the web container's admin console connects to through the shared `browser-console` volume
- **Input:** `xdotool` for OS-level X11 mouse/keyboard events (CDP input is only the fallback of the selector actions)
- **Browser window:** `--window-size=1440,900` (Chrome sizes itself without a WM; nothing emulates a viewport, so the page has the size of the window). The real X11 window comes out 1439x899 and the page viewport inside it 1439x812 — an 87px UI inset that `visual.py` derives per capture rather than assuming
- **Visual mode:** `/screenshot` records the coordinate frame it captured in; `/interact` clicks a point on it through xdotool. See the Cloudflare interstitial section below
- **Locale:** `LANG=en_US.UTF-8` (generated via `locales` package)
- **Timezone:** `TZ=Europe/Berlin` (OS-level, not CDP emulation)
- **Resources:** 3GB memory and 2GB shm by default (`BROWSER_MEMORY_LIMIT`, `BROWSER_SHM_SIZE`), no CPU limit
- **Monitoring:** Background resource monitor (30s interval), request logging, page crash handler, Chrome stderr logging with `CHROME_LOG_STDERR`
- **Health endpoint:** `/health` (basic) or `/health?v=1` (Chrome process detail, memory breakdown)

### DataDome (NYTimes) — Fixed

Two separate DataDome detection vectors were fixed:

**1. CDP Input Events:** DataDome detected CDP-dispatched input events (`Input.dispatchMouseEvent` via `page.mouse.move()`) through screenX/pageX coordinate leaks.

**Fix:** Replaced CDP input with OS-level X11 events via `xdotool`:
- `xdotool mousemove --screen 0 X Y` for mouse movement
- `xdotool key Page_Down` / `xdotool key Page_Up` for scrolling
- `xdotool mousedown 1`, a dwell, `xdotool mouseup 1` for clicks

xdotool sends events through the X11 event pipeline, which Chrome receives as genuine OS input — indistinguishable from real hardware. Also removed `timezone_id` param (CDP `Emulation.setTimezoneOverride`) in favor of OS-level `TZ` env var.

**2. Route-Based Injection:** Patchright's `_evaluateOnNewDocument` only pushes a script to an array. A registered init script is injected by changing the HTTP response: the driver intercepts the document through `Fetch`, prepends a `<script>` tag, and serves the modified HTML via `Fetch.fulfillRequest`. In February 2026 DataDome blocked sessions that did this, even with a `"void 0;"` init script.

**Fix:** Register no init script on a page that opens a site, so no response is rewritten. Patchright 1.50.0 still sends `Fetch.enable` for every page it attaches to (`setRequestInterception(true)` in `crPage.js`) and continues each request unchanged, so `Fetch.enable` alone is present on every page. If a script is ever needed before a page's own, `Page.addScriptToEvaluateOnNewDocument` injects it without changing the response, but Patchright's `add_init_script` does not use it.

### Cloudflare Challenge (economist.com) — Fixed

Cloudflare challenge page ("Just a moment...") would spin forever when navigated via automation, but resolved instantly via manual VNC browsing with the same browser instance. Root cause: CDP commands detectable during the challenge fingerprinting window.

**Two detection vectors:**

**1. CDP Page.navigate:** `page.goto()` sends the CDP `Page.navigate` command. Manual browsing uses the address bar (keyboard input). Cloudflare's challenge JS can detect that navigation was triggered programmatically.

**Fix:** Navigate via xdotool keyboard input — `Ctrl+L` (focus address bar), type URL, `Enter`. Uses X11 events identical to manual browsing. Every address opened in the profile's own tabs is typed, in new and reused sessions alike, and one that fails is reported rather than sent over CDP. Patchright is connected throughout and hears the navigation commit.

**Two exceptions use `page.goto`.**

- A retry on case. The omnibox folds case against addresses it remembers, so typing `/article` goes to a remembered `/Article` and the server never sees the typed spelling. Turning off saved history does not stop it (measured; shortcuts are the likely second source). When a typed navigation lands on another spelling of the requested address, the one retry uses `page.goto`, because no keystroke reaches that address.
- A page read through a named VPN exit (`_goto_through_exit`). It opens in a fresh context, whose proxy setting is what picks the exit, and loads with `page.goto`.

**2. CDP Runtime.evaluate during challenge window:** Immediately after navigation, we called `page.evaluate()` for DataDome detection. This sends `Runtime.evaluate` CDP commands while Cloudflare's challenge JS is running its fingerprinting checks. The challenge detects active CDP usage and fails.

**Fix:** Added a passive wait of 2 to 5 seconds (no CDP evaluate calls) after navigation. DataDome and captcha checks moved to after this window. `page.wait_for_timeout()` is a pure timer that doesn't send CDP commands.

A page whose window title is a challenge's first gets 8 seconds to clear by itself (`CHALLENGE_SELF_CLEAR_S`), while only the title is read, over X11. The passive wait follows, and then the press described below.

### Cloudflare Interstitial Checkbox (visual mode) — Fixed

The "Verify you are human" checkbox on a Cloudflare managed challenge cannot be
pressed by anything this container previously had. It lives in a closed shadow
root inside a cross-origin `challenges.cloudflare.com` frame, so no selector
reaches it and `page.click` has nothing to resolve; and the challenge rejects a
CDP-dispatched click for the same reason DataDome does, which is the whole
subject of this document.

**Fix:** press it with the pointer. `/interact` gained `click_at`, `hover_at`,
`key`, `type` and `click_challenge`, all of which drive X11 through xdotool and
none of which send a CDP input command. A click is `mousedown`, a dwell, then
`mouseup` via XTest, approached along the same Bezier path with Gaussian timing
that `simulate_human_behavior` uses — a pointer that teleports onto a checkbox
and fires has no movement history, and the movement history is part of what the
widget scores.

**The coordinate frame, which is the part that had to be right.** A click read
off a screenshot is in the picture's pixels; the pointer acts in X11 screen
pixels; the difference is where Chrome's own UI sits above the page. That inset
is **not** available from the page: with no window manager on Xvfb, Chrome
reports `window.screenX` and `window.screenY` as `0,0` whatever the truth is
(measured, not assumed). It is derived instead from the X11 window geometry and
the captured PNG's own IHDR dimensions — a 1439x899 window holding a 1439x812
capture has 87 pixels of tab strip and omnibox above the page. The capture's
size is read from the PNG rather than computed as `viewport × dpr`, because
those two disagree by about 15 pixels whenever a scrollbar is in play and do so
silently. The horizontal inset is zero — the viewport starts at the window's
left edge, so a narrower capture is a scrollbar gutter on the right, not a
margin on both sides. `browser/visual.py` owns all of it.

**Verified end to end**, twice, against `https://nopecha.com/demo/cloudflare`
with a fresh profile: `scripts/poc_visual_cloudflare.py` passes the interstitial
in one round, both when the container locates the widget itself
(`click_challenge`) and when a point read off the delivered screenshot is sent
as `click_at` — (293, 337) in the picture converted to (293, 424) on the screen
and landed on the checkbox.

**What this says about CDP during a challenge.** `page.screenshot()` is a CDP
command and was issued repeatedly with the interstitial on screen, as was one
`Runtime.evaluate` per capture for the staleness record, and the challenge still
passed. So the 2024 finding above is narrower than it reads: what the challenge
scores is the *fingerprinting window* immediately after navigation, not CDP
traffic in general. The passive wait stays. `/screenshot` accepts
`measure: false` to skip even that one evaluate for a caller who would rather
not find out the hard way.

**Pressed by the endpoint, not left for the caller** (ISSUE-562). `click_challenge`
was reached only through `/interact`, so a `/render` or `/browse` that met a
challenge answered `captcha` and left the tab on the interstitial. Unattended
callers never pressed it, and a tab left there reached V8's heap limit in about
ninety seconds, taking any tab sharing its renderer with it. `_solve_challenge`
now makes the same press as soon as either endpoint, or an `/interact` list
that did not press itself, meets a challenge: a `measure: false` capture for
the coordinate frame, then the `click_challenge` arm, then the title wait and a
`detect_captcha` re-check. One press per request, since pressing while a
challenge works starts it over; a `captcha` answer after it carries
`challenge_press` saying what the press did.

**When the press comes** (measured 2026-12-26 on an arm64 Mac, Chrome
158.0.8127.107, `nopecha.com/demo/cloudflare`, a fresh profile per run). The
widget showed its spinner for about two seconds and drew the checkbox three
seconds after the title came up, and changed no more until it was pressed. With a 15-second title wait and the
page's own reads ahead of the press, the press came 24 to 30 seconds after the
title and `/browse` took 34 to 41 seconds. With the 8-second wait and the press
ahead of those reads, it came 15 to 18 seconds after the title and `/browse`
took 29 to 36. Every run cleared: three of the first, six of the second, and
three with a 6-second wait. A challenge that clears by itself was not among
them. The rest of the time is the settle pauses, the press itself, and the
simulated reading of the page behind the challenge. The 8 seconds leave room
for a slow host, where a press on the spinner would be wasted and there is only
one. A challenge with no widget to press gets the 15-second wait that follows a
press as well, since it can only clear by itself. The title is read once the
new document has arrived, since a used tab shows the last page's until then.

**A page read through a VPN exit is pressed in its own window.** Its fresh
context opens a second window of the same size over the profile's, and with no
window manager a click reaches whichever is on top. So the solver takes the
window's id: it raises that window before the capture and before the press
(Chrome does too, on `Page.bringToFront`), checks that it is on top, and does
not press (`window_not_found`, `window_not_raised`) when it cannot be told
or raised, since the click would land on a page with the user's sign-ins. The
profile's window is raised and focused again when the read ends, for the next
typed address. Between two windows of one size `chrome_wid` takes the older.

### The scroll was the last model-driven evaluate — and the weakest scroll

`/interact`'s `scroll` ran `page.evaluate("window.scrollBy(0, N)")`, which is
vector 2 above, on pages the container was sent to deliberately rather than on
its own initiative — `simulate_human_behavior` three functions away had always
scrolled with `xdo_key("Page_Down")`. So the model-driven path was the one
still sending `Runtime.evaluate` and the autonomous path was not.

It was also the wrong mechanism regardless of detection. `window.scrollBy`
moves the *document*. It does not move the pane under the pointer, which is
what a chat log, a code viewer, a results list inside a modal, a PDF.js viewer
and a map all need — so the cases visual mode exists for were precisely the
cases where the scroll did nothing useful, and the look-act loop degenerated
into scrolling the page behind the widget.

**Fix:** two scrolls, addressed differently. `scroll_at` moves the pointer to a
converted picture point and turns the wheel there — X11 numbers the wheel as
buttons 4 and 5, so a tick is a `mousedown`/`mouseup` pair through XTest in the
same button space a click already uses, and Chrome routes a wheel event to
whatever is under the cursor. Ticks are spaced with Gaussian gaps for the reason
a click has a dwell: a burst at zero interval is a signature of its own. The
keyless `scroll` sends `Page_Down`/`Page_Up`. Nothing on either path evaluates.

**The keyless scroll uses `key_native`, not the `xdo_key` the autonomous path
uses, and that difference is deliberate.** `xdo_key` routes through
`xdotool key --window`, which is XSendEvent, so its events arrive carrying
`send_event=True`; `key_native` focuses the window and fakes the event at the
server, which is XTest. `simulate_human_behavior` has always used the first and
is left alone — it scrolls on the container's own initiative, on pages nobody
was sent to. This is model-driven page-level input, and the `key` action beside
it already takes the XTest path on the stated ground that page input should be
indistinguishable from hardware; a page-level scroll is page-level input. It
also needs no window id, so it has one fewer way to do nothing quietly.

**Unverified, and the measurement worth taking**: whether a page can actually
tell the two apart here — a `keydown` listener logging `event.isTrusted`,
driven once through each in a live container. The switch is defensible on the
container's own criterion either way, so nothing rests on the answer; it would
settle whether the autonomous path should move too.

ctrl plus wheel falls out of the same primitive and is the browser's own zoom
gesture, so `scroll_at` takes a modifier held across the ticks — which is how a
map zooms at a point. The modifier is an allowlist rather than a pass-through:
the value reaches `xdotool keydown` and is chosen by the caller, and a key
nobody vetted would be held down across whatever runs next.

### Behavioral Realism Improvements

Replaced uniform-random timing model with human motor patterns:
- **Gaussian timing** — every pause is a bell curve clamped to a range (`browsing.gauss_clamp`), matching real motor control
- **Fitts's Law speed profile** — slow at start (acceleration), fast in middle, slow at end (deceleration) via `0.008 + 0.014 * (1 - sin(progress * pi))` seconds a step
- **Reading pause** — 2-5s after page load (`_challenge_settle_pause`), before any interaction
- **Micro-jitter** — up to 1.5px of uniform perturbation on each mouse position
- **Idle moments** — 20% chance of a further 0.2-1.2s pause between movements (thinking/reading)

## Signals that do not work, and one test shape that lies

Three findings, each measured rather than reasoned. They are here because all
three look like reasonable ideas on paper and all three are wrong in a way
that leaves the code looking correct.

### `document.visibilityState` is not a foreground probe here

Every tab reads `visible`, background ones included, measured on the shipped
build. Sessions are tabs in one Chrome window on Xvfb with no window manager,
and nothing in that arrangement marks a tab hidden the way a real desktop
would — so a check asking the page whether it is in front is answered `visible`
by whichever tab is asked, and a caller reading it as a foreground test gets a
`True` that means nothing.

What does track the foreground tab is the **X11 window title**, which is the
one signal outside the page. Chrome ends it with ` - Google Chrome` in every
window, and `xdotool.window_title` takes that off, so what its readers compare
is the page's own title. That is also what `xdotool.wait_for_challenges`
polls, so there is no second mechanism to build — a question about
which tab is in front is asked of the window, never of the document.

### The frame arm cannot corroborate a challenge verdict

`browsing.challenge_boxes` walks `page.frames` and calls `frame_element()` and
`bounding_box()` on each candidate. Every one of those is CDP into the live
challenge window.

So the tempting idea — take the title-based verdict and confirm it by looking
for a challenge frame before acting — spends CDP at exactly the moment the rest
of this document says not to. It would undo the protection it was meant to
strengthen, and it would do so invisibly, because the corroborating call
succeeds and the page still loads. The title verdict stands alone on purpose;
where a second opinion is wanted, it has to come from outside the page.

### A test that 500s before reaching its subject, and passes anyway

Three instances of this turned up in one day. The reusable one: a page double
with no `screenshot` method, handed to the capture endpoint. The endpoint
raised `AttributeError` and answered 500 long before `build_capture` ran — and
the test asserted `"evaluate" not in page.calls` and passed, because a call
that never happened satisfies a negative assertion exactly as well as a call
that was correctly avoided.

The shape generalizes past this repository: **a negative assertion cannot tell
"the code did the right thing" from "the code never got there."** Any test
whose whole claim is that something did *not* happen needs a positive
assertion beside it — that the response was the one expected, that the subject
actually ran — or it will go green for a build that is entirely broken. On a
tier asserting against a live artifact, run the control and write down what it
turned red.

## Open Issues

### Chrome Version Lock

Pinned to Chrome 158.0.8127.107. On 159 the Cloudflare checkbox takes the press and the challenge is served again (#1394). Measured 2026-12-22 against `nopecha.com/demo/cloudflare`, with this directory's code, one exit address and a fresh profile per run: 153, 156, 157 and 158 cleared it, 159.0.8154.58 and 159.0.8154.112 never did. Neither removing the egress proxy nor dropping our launch flags changed the result on 159. The trigger is the output of `Math.tanh()`: V8 commit `71a27db3fb6` reimplemented it, and the last digits differ from 158's. With 158's results put back, 159.0.8154.112 cleared the page. Overriding `Math.tanh` is not a fix to ship: the tested override misses web workers, and a site can detect it. Why ordinary 159 users are not blocked is not known. `scripts/bump-chrome.sh` in the istota repository tests a version and moves the pin. Run it on the deployment's network and architecture: on an arm64 development machine on another network, 159.0.8154.112 cleared the page 3 of 3 the same day, as 158 did, so a pass there does not show that a version is safe to take. Which of the two makes the difference was not tested.

### Patchright Version Lock

Pinned to Patchright 1.50.0. Version 1.57.2 regressed on `Runtime.enable` avoidance and Playwright artifact cleanup. Monitor Patchright releases for fixes, but test thoroughly before upgrading.

### ~~Container Runs as Root~~ — Fixed

Entrypoint drops to a non-root `browser` user via `setpriv` for every service: websockify, the egress proxy and the API, which starts Xvfb, x11vnc and Chrome. Chrome runs with its own namespace sandbox, which the compose file's seccomp profile allows, so nothing shows the `--no-sandbox` infobar and the flag is not on its command line.

## References

- [Castle.io — Why a classic CDP detection signal stopped working](https://blog.castle.io/why-a-classic-cdp-bot-detection-signal-suddenly-stopped-working-and-nobody-noticed/)
- [Rebrowser — How to fix Runtime.Enable CDP detection](https://rebrowser.net/blog/how-to-fix-runtime-enable-cdp-detection-of-puppeteer-playwright-and-other-automation-libraries)
- [Rebrowser Bot Detector (source)](https://github.com/rebrowser/rebrowser-bot-detector)
- [Rebrowser — Sensitive CDP methods](https://rebrowser.net/docs/sensitive-cdp-methods)
- [Castle.io — How to detect scripts injected via CDP](https://blog.castle.io/how-to-detect-scripts-injected-via-cdp-in-chrome-2/)
- [Patchright GitHub](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright)
