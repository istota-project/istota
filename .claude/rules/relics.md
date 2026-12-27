---
paths:
  - "src/istota/relics/**"
  - "src/istota/skills/relics/**"
  - "web/src/relic-viewer/**"
  - "web/src/routes/relics/**"
  - "web/mock-relics/**"
  - "web/src/lib/components/relics/**"
  - "web/src/lib/components/public/Relic*.svelte"
  - "tests/support/relic_probe/**"
  - "tests/image/*relic*"
  - "tests/test_relics_*.py"
---

# Relics

A relic is one self-contained HTML file the agent made, served from the install's own origin at `/istota/relics/<id>/`, to its owner alone until they share it at `/r/<token>`. Its code is treated as hostile. Settings are `[relics]` (`enabled`, `max_per_user`); every other cap is a constant in `relics/store.py`. The user's side is `docs/how-to/chat/make-a-small-app.md`, the accepted risk `docs/explanation/security.md` ("Pages that Istota makes").

| Module | Holds |
|---|---|
| `policy.py` | The frame's sandbox value and every header. Pure, stdlib-only, loaded by path from the probe |
| `document.py`, `storage.js` | The served HTML: the storage script in front of the page's own; `unloadable_refs` |
| `check.py` | `unloadable_refs` in a child process |
| `store.py` | The one writer of the three tables and of `{db_path.parent}/relics/` |
| `viewer.py`, `web/src/relic-viewer/` | The page around the frame |
| `routes.py` | The owner's pages, `share_routes.py` a visitor's and the preview, `owner_routes.py` the API of the list in Files |
| `sharing.py` | A share as its owner may see it |

## Two documents, two policies

The viewer is our page on our origin. It holds one frame, and the relic in it has no origin (`sandbox="allow-scripts allow-modals"`). **`allow-same-origin` beside `allow-scripts` undoes everything**, since the frame could then take its own sandbox off; `tests/test_relics_policy.py` refuses it in every value `policy.py` composes. `allow-modals` is for `window.print()`.

Each layer closes something the others do not:

- The document's `Content-Security-Policy` repeats the sandbox and names no host, so it holds when the document is opened without the viewer.
- The viewer's `frame-src` names one path. That is what stops the frame from carrying data out by navigating itself, and nothing in the document's own policy can.
- `Connection-Allowlist: ()` closes `preconnect`, `dns-prefetch`, `rel=prerender` and WebRTC, which the content policy leaves open. Chromium alone has it. It is a draft, with no position from WebKit or Mozilla.
- `Cross-Origin-Opener-Policy: same-origin` on the viewer. `top.opener.postMessage` works from a sandboxed frame.
- `document_request_refusal` serves `/document` only with `Sec-Fetch-Dest: iframe` and `Sec-Fetch-Site: same-origin`. A request with neither cannot be told from somebody opening the address, so an old browser is refused. The viewer cannot read a refused frame, so `routes._viewer_page` decides it on its own request and answers the `old_browser` page.

**`/document` never answers with a redirect.** A content policy stops checking the path once a request was redirected, and `frame-src` is a path. An address of any other shape under `/r/` is caught by `not_a_link`, so the framework makes no slash redirect there.

The page's title is the agent's text and reaches the viewer as escaped JSON in one attribute. The viewer takes four message types (`messages.ts`), checks `event.source` against its own frame, and draws nothing from a message as markup. An outside link opens only from the viewer's own anchor, off for 600 ms after its address changes, so that a page cannot put it under a finger on its way down. It is a real `<a target="_blank">`, since the iOS app refuses `window.open`.

### The window on a phone

- **The viewer keeps the frame inside the safe areas, and the page knows nothing of them.** The viewer's viewport has `viewport-fit=cover`; without it the iOS app reports every inset as 0 and draws the page under the clock. WebKit then gives the frame's page the insets of the window, wherever the frame lies (iOS 26.5 simulator), so `document.compose` puts `0px` for each `env(safe-area-inset-*)`, or a page that pads by them would do it twice.
- **`way-back.ts` decides whether there is a bar with a way back**: in the iOS app, which has no Back button, and in Istota on a home screen, for a relic opened from it. A relic's own icon and a browser get none. The address is the page the relic was opened from, and never `history.back()`, since the frame's page can add entries and hold the reader there. WebKit has no referrer after a reload, so it is kept in `history.state`. Going back saves first and asks before it loses something, as Reload does.
- The iOS app lays its keyboard over the page. The viewer ends above it (`onKeyboardGeometry`), and `storage.js` scrolls the focused field into view when the frame gets shorter.

### What was measured (2026-12-26)

"Out" means a listener on another port received something from the relic.

| | Chrome 159 macOS, 158 in the browser image | Safari 27 macOS | iOS 26.5 simulator | Firefox 162 macOS |
|---|---|---|---|---|
| Cookies, storage, service worker, the viewer's DOM, our API with the session | closed | closed | closed | closed |
| Requests, sockets, workers, forms, moving the frame or the top page | closed | closed | closed | closed |
| `preconnect` | closed by the header alone | out | out | out |
| WebRTC, also from a `srcdoc` frame | closed by the header alone | out | out | out |
| `rel=prerender` | closed by the header alone | not reached | not reached | not reached |

- No browser measured obeys `webrtc 'block'`. It stays because it costs nothing.
- `preconnect` carries data in the host name it looks up, so closing WebRTC alone would gain nothing.
- Taking `RTCPeerConnection` away in the page is no boundary: a `srcdoc` frame has its own.
- Not measured: Edge, Chrome on Android, a real iPhone. `/r/` has run in the image's Chrome only.

The user accepted the limit outside Chromium. `document.unloadable_refs` refuses open uses of these ways at save, which is a help and not a boundary. The skill text and the docs state it too, so a change to what a browser does is a change to all three.

## The probe

`tests/support/relic_probe` tries every way out twice in one run: in an unprotected page (`c`) and as a relic (`p`). A way counts as closed only where `c` reached the listener, `p` said it `attempted` it, and nothing arrived from `p`. Leave any of the three out and a page that never ran reads as a page that was held. The listener's record is the evidence, never the page's view of its own request.

By hand in any browser: `uv run python tests/support/relic_probe/server.py --out DIR`, then `/start?label=NAME`. In the browser image: `tests/image/test_relic_sandbox.py` (the policy, with a server of its own) and `tests/image/test_relic_viewer.py` (the composed page, the built viewer and the real app, at the owner's address and at a shared one). `RELIC_PROBE_WITHOUT="<header> ..."` leaves headers off, which is the negative control:

- without `Connection-Allowlist`, the ways it closes turn `test_nothing_leaves_a_relic` red
- without `Cross-Origin-Opener-Policy`, `opener` does
- without `Content-Security-Policy` alone the run stays green, because in Chromium the allowlist closes the same ways. Leave off both, and nearly everything is out

A new header or a new way out goes into the probe first. A change to `policy.py`, `storage.js` or the viewer owes both image tests, and a run by hand in Safari and Firefox when it touches what they rely on.

## Who may open one

**One question, asked per request for one id**: `routes._may_open`. The owner's web session, or a live device of that relic. Nobody, another user, an admin, an ended device, an unknown id and `[relics] enabled` off get one answer, a 404 page for the viewer and a 401 or 404 for the rest, so none of them says whether a relic exists. A new route under the relic's address depends on `_may_open` and decides nothing by itself.

A device is a row of `relic_devices`: a browser let in by a `relic_device` link (`sandbox.md`, "Secret links"). Its cookie goes to `Path=/istota/relics/<id>/` alone. The row carries the owner's credential epoch, so "Sign out everywhere", a new password and a disabled login end it.

**The launch key** is for an icon on a phone's home screen, which may start in a storage without the browser's cookie. It is `HMAC(cookie)`, so the manifest can name it to its own device while the table holds two digests, and the key does not lead back to the cookie. In the icon's own storage the key then becomes the cookie: one row, two values, and not one-use. The viewer's script takes it out of the address, nginx logs nothing under the path, and `lib/url_redact` takes it out of text a model reads. The manifest link needs `crossorigin="use-credentials"`, or the browser asks with no cookie and is refused.

## Sharing

**A person decides, on a version they were shown.** The agent's `share` only sends a `relic_share` link. Both ways of sharing pass a digest, and `store.share` hashes the file's own bytes against it, since the row's digest can be behind after a crash. A save in between is `changed` and shares nothing. An instruction hidden in a mail can steer a later save, which is why "this version" is the default and following is a choice.

- A copy is a file named by its own digest (`<id>.<digest>.shared.html`), and `shared_document` hashes it again before serving. A copy that is lost or altered is refused, never replaced by the live page.
- **The page never learns the link.** It can read its own address, and outside Chromium it could send that out. So its document is loaded with `frame_key`, an HMAC of the token, which opens the document and not the viewer. The preview behind a one-use link has `secret_links.preview_key` for the same reason.
- `/r/` is outside `/istota/`, and `NoCookies` takes the cookies off the request before anything reads them. The owner sees what a visitor sees.
- Stopped, expired, unknown, a lost copy and a disabled or removed owner answer the same `ended` page.
- "Sign out everywhere" leaves shares alone: they act for nobody. A disabled or removed account ends them.
- The token is a `secrets` row, service `relic_share`, which is registered nowhere else. So no list of a user's credentials has it, and no task can be granted it. The agent reads the address with `relics list` on the owner's own turn, never in a scheduled job. The skill's program has no master key, so its `setup_env` reads the tokens in the daemon when the task begins and the proxy hands them to that program alone, as `RELICS_SHARE_TOKENS`; a share made after that reads as `address_missing` until the next turn. A test of anything here that needs a key runs in the environment a task builds (`_as_a_task_runs_it`), or it passes on a key production does not have. The chat message with the address is `private-relic_share:`, left out of Talk context and of push previews, and `text_for_model` gives fixed text for it; only `reply_snapshot`, the owner's own reply to it, has the address.

## Storage

A page with no origin has no `localStorage`, so `storage.js` stands in: reads come from a copy the server put into the document, and each write is posted to the viewer, which sends it on.

- **For the owner** `saver.ts` collects writes and sends one merged change to `PUT data`. The server merges by key, so two devices that change different keys both keep theirs. A change is kept and tried again until it is saved; a lost session shows a notice and leaves the page up, because moving to the sign-in page would drop what was not saved.
- **One key for each entry of a list.** The merge is by key, so a list under one key loses what another device added. The skill text asks for a key per entry, the mock's relics do it, and 500 keys is why it also says to group small entries.
- **`relics.data_version` counts the changes to `data`.** `merge_data` raises it in the same transaction, and leaves it when a save changed nothing. The viewer's `view` and `/version` carry it, and `PUT data` answers `{before, after}`. Another number than the page knew, in a check or in the `before` of its own save, is another device's change, and the viewer offers a reload in the notice that "Updated" uses. Compare it with "not equal" alone: a restored database can have a lower one. A `/version` answer that overlapped a save of this page is ignored, since it cannot say whose change it counted. The view is made before the document, so a write in between costs a needless notice and hides nothing. The page is never reloaded unasked, and it is not told: no message goes into the frame. A visitor's page gets no counter.
- **What is not saved is not dropped in silence.** Once a save has failed, the owner's view asks before it closes (`beforeunload`). Before that the flush on hiding covers it. Reload in a notice saves first and does not go on while something is unsaved. It then offers "Reload anyway", off for the same 600 ms as an outside link. A browser asks only after the reader has touched the page. A tap inside the frame counts in Chrome (`tests/image/test_relic_viewer.py`), and in Firefox 162 and Safari 27 on macOS (tried on 2026-12-27). Safari on iOS (26.5, simulator) never asks: it does not run `beforeunload` on a reload, on a page without a frame either. So the "Not saved" notice says itself that closing loses the changes.
- **For a visitor** nothing goes to the server, and there is no route for it. The document says `null`, the viewer leaves the visitor's own entries in the frame's `name`, and `visitor.ts` keeps them in one entry of its `localStorage` under the share's id. That storage is the web app's too, so no key a page chooses is ever a key there, and the size of all shares together is held.
- The caps are counted alike in the page, the viewer and the server (UTF-8 bytes of keys and values), so a write the page accepts is one the server takes.
- The saved data goes in as pairs and not as an object, where `__proto__` is not a key, with `<` and `>` escaped. The script is placed after the doctype. The policy is in a header, so a wrong place can break saving and never the sandbox.
- No verb reads saved data, by decision: it is what people typed.

**A browser fires no `submit` event in a frame without `allow-forms`**, so a page with an ordinary form did nothing. `storage.js` fires it instead, for a press on the form's button, Enter, and `requestSubmit`, after the fields' own validation. Nothing is ever sent. `allow-forms` stays off, since what was measured was measured without it.

`location.reload()` in a relic breaks its frame until the viewer is loaded again, since the frame may not load its own address. The skill text says so.

## Files and rows

- `save` renames the file into place inside the row's `BEGIN IMMEDIATE`. A crash leaves a file without a row or a row behind its file, never a torn file, and the hourly `relics-reconcile` gate repairs both.
- **Foreign keys are off on framework connections**, so the schema's `ON DELETE CASCADE` does nothing. Whatever deletes a relic deletes its devices and shares by hand: `store.remove`, `reconcile` and `removal_archive.archive_relics`. A share goes through `store.end_shares`, which takes its `secrets` row too. A fourth table needs a line in all three.
- The directory is under `db_path.parent`, which every sandbox masks. The `save` verb is the only way in. The database snapshots do not hold the HTML files; a row without its file is `missing`, and the owner is told to have it saved again.
- The Relics view of Files is the one list of a user's relics (`.claude/rules/web-ui.md`). Web search finds a relic by title and name (`search/framework.py`).
- No log line has a title, a saved value, a token, a key or a source path. Lines name the relic's id and a reason.

**`save` checks the page in a child** (`check.py`, over `sandbox/child_pipe`). `html.parser` takes time that grows with the square of some input, and a mail or a web page can have steered the file. The parent kills the child at 15 seconds, the child's own alarm ends it if the parent is gone, and on Linux its memory is capped. A check that does not finish refuses the page.

## The skill

`relics starter|save|list|link|share|unshare|remove`, host-side. `_caller` is the gate of every verb but `starter`: the task's own row (`_turn_access.calling_turn_passes`), the scopes the proxy withholds, and the incognito flag, never the command line. So a guest, a correspondent, a task nobody asked in a shared room and a public job are refused. A text message is as well, unless the user added `relics` to `weak_turn_scopes`; widening that default is the user's decision. `link` and `share` also ask `secret_links.turn_refusal`, which refuses a scheduled job. The skill needs the `web` and `relics` capabilities.

**`starter` prints `relics/starter.html`**, the page the skill tells the agent to begin with: raw HTML and no envelope, since the task redirects it into a file. The agent reads that file before it edits it, so it stays short, and no formatter runs on it. The skill text names its classes and colours, and a test holds the two together. Most colours are the web app's. `--chart-1` to `--chart-4` pass the usual colour-blindness checks on the page and on a card in both themes. In the light theme the last three are under 3:1, which is why the text asks for labels or a table. The dark block is for `screen`, so a printed page is light. A relic follows the web app's own light or dark choice, since a frame takes its colour scheme from the page around it (seen in Chrome 159; Safari and Firefox not checked).

**`web/mock-relics/` holds the toy relics of the mock server**, one for each name in `mockRelics` (`web/vite-mock-api.ts`). The mock fills their empty `<style id="starter">` from `starter.html` on each request, so a change to the starter shows in all of them. `npm run build:render` once, then `VITE_MOCK_API=1 npm run dev`, and open Files > Relics. A second tab is another device. A test holds them to what `save` accepts.
