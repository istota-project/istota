# The web app

This page covers the web service and the browser app: how a phone finds an install and signs in, how a session is made and revoked, how chat streams, how a notification is raised and closed, and the API routes. The user-facing behaviour is in [the web app](../../reference/web-interface.md), [web chat](../../reference/web-chat.md), [notifications](../../reference/notifications.md), [search](../../reference/search.md) and [the workspace](../../reference/files/workspace.md). Those pages carry no source paths, so a change to the code below has to be carried to them by hand. `tests/test_docs_inventories.py` holds the address table of the first one to the folders under `web/src/routes`.

The frontend is SvelteKit with adapter-static, served at `/istota`. The backend is FastAPI. In the stack it is a compose service of its own, `web`, beside the scheduler's `daemon`. The image builds the frontend, and the stack's nginx is the only listener.

## iOS server discovery

`GET /istota/api/mobile/config` is an anonymous, read-only compatibility endpoint for the generic iOS shell. It returns mobile protocol major `1`, minimum app version `0.12.0`, the `/istota/` web base path, the versioned browser-handoff mode, and `auth.pairing` (`{"versions": [1]}`), which tells the app it can sign in by [scanning a code](#ios-sign-in-by-qr-code). All paths belong to the origin that answered the request. The response contains no account details, provider URLs or credentials, sets `Cache-Control: no-store`, and stays below 512 bytes. It never fetches an address supplied by a caller or changes a session.

The installation needs device-trusted HTTPS, a configured public name (`[site] hostname`, or `public_hostname` beside a local one), and the existing `/istota/` web prefix. Discovery returns 503 when no public origin is configured or that origin uses local plaintext HTTP. Host and forwarded-host headers cannot supply that configuration. The endpoint does not make the web build relocatable to arbitrary subpaths. Entering only an origin lets the app try `/api/mobile/config` and then the existing `/istota/api/mobile/config` after a 404 or 410.

An outer proxy must expose the compatibility endpoint without cookies, Basic Auth, a client certificate or its own login page. Those login walls are unsupported for generic setup; the installation's own browser sign-in can still use its identity provider. VPN/LAN access also needs working DNS/routing and a certificate iOS trusts, including an administrator-installed trusted CA where appropriate. Local-network permission is separate from certificate trust. The existing loopback-only no-auth and local-login-code restrictions remain in force.

`location_ingest_path` is `/webhooks/location` when the deployment enables location, otherwise null. The operator must route that path on the same HTTPS origin to the webhook receiver. This flag does not enroll a user, reveal an ingest token or override their location preferences; enrollment still requires an authenticated user and explicit consent.

The `push` object describes deployment configuration. `push.delivery` is one of two values:

- `unavailable`: push is disabled, automatic dispatch is off, an APNs provider setting is missing, or the installation sends through a relay (below).
- `direct`: push and automatic dispatch are enabled with `[push] delivery = "direct"`, and an APNs key path, key ID, team ID and topic are configured. Discovery does not read the key, contact Apple, check topic authorization or prove delivery. The daemon still needs its key file, HTTP/2 support and credentials authorized for the binary's topic.

Two further keys appear beside it rather than as other `delivery` values, since apps 0.12 to 0.14 refuse an unknown one. `push.private` (`{"versions": [1, 2]}`, the private push envelope versions the installation accepts) is present when a direct installation has `content = "private"` and a signing key. On a relay installation (`delivery = "relay"` with dispatch on), `push.private` is `{"versions": [1, 2]}` as well, since the relay verifies each route by the envelope version it enrolled for, and `push.relay` carries `{"versions": [1], "url": <relay_url>}`. See [private push and relay delivery](#private-push).

A self-hosted operator must not receive the app publisher's APNs signing key. A generic app can connect without push; permission granted by iOS alone does not establish a delivery path. Use the existing operator push diagnostic to test APNs acceptance, which is still not proof that an alert appeared on the device.

### Connection-bound push registration

The generic iOS app (0.12.0 and later) adds `connection_binding`, a lowercase UUID, and `connection_generation`, a positive integer, to `POST /istota/api/push/devices`. Both are optional, but they are sent together or not at all. Older apps send neither and keep their current registrations and payloads. For a bound registration, every alert's `istota` routing object repeats both values, and the app does not open an alert whose values are not its current connection. Badge-only updates carry no routing.

`POST /istota/api/push/devices` answers 409 when the account already has 20 devices and this one is new, and 429 past 60 registrations in ten minutes.

The binding limits what a tap opens. It does not stop iOS from displaying an alert or applying a badge that an old server already sent, and removing a registration on the phone does not remove it from the server. If the app could not reach the old server when it disconnected, remove the device under Settings > Notifications on that server.

## iOS browser sign-in

The server supports browser approval and a one-use session handoff for mobile protocol 1. Ordinary browser sign-in and older iOS clients retain their existing redirects when no mobile request is pending.

| Route | Contract |
| --- | --- |
| `POST /istota/auth/mobile/requests` | Anonymous JSON with `challenge` and `state`, each a canonical base64url 32-byte value. Returns `request_id`, `authorize_path` and `expires_in: 600`. |
| `GET /istota/auth/mobile/authorize/{request_id}` | Requires a live request. Signs in through the login page if necessary, then serves the approval page, which shows the account and configured installation for explicit approval. |
| `POST /istota/public/api/mobile-approve` | The approval page's JSON post, `{request}`. Requires live authentication, a matching Origin and the page's CSRF token. Answers `{state: "redirect", redirect}` naming the fixed `com.cynium.istota.auth://complete` callback with only `request_id`, `code` and `state`, and the page goes there. The old form post to the authorize address answers 405. |
| `POST /istota/auth/mobile/pair` | Anonymous JSON with `pairing`, `challenge` and `state`: a [QR sign-in code](#ios-sign-in-by-qr-code) in place of the browser approval above. Spends the code and returns `{request_id, code, state}` for the exchange. Replay 409, expired or cancelled 410, other invalid proof or a changed credential 400, at most 10 attempts per source per 10 minutes. |
| `POST /istota/auth/mobile/exchange` | Anonymous form with `request_id`, `code` and `verifier`. Consumes the verifier-bound code, replaces all ambient session fields with a fresh ordinary session, and returns a 303 to `/istota/auth/mobile/complete`. |
| `GET /istota/api/mobile/session` | Requires the handoff's live signed session. Returns `{request_id, user_id}` so a native client can confirm the exact exchange before enabling its bridge. An ordinary browser session is not a receipt. |

The native POSTs accept at most 4 KiB, including streamed requests without Content-Length. Content type and any Origin are checked before reading; Origin must match the configured scheme, host and effective port. Duplicate or unknown fields, malformed encodings and invalid proofs are refused. These routes sit outside the API prefix: the existing guard still refuses ordinary anonymous API bodies without reading them. Responses are not cacheable, and no broad CORS policy is added.

The browser continuation is one request ID in the signed session, rechecked against its ten-minute database expiry after password, email-code, local-code or Nextcloud login. It is never an arbitrary return URL and never replaces OAuth state. Approval codes live for at most 60 seconds. Redemption rechecks account authority and consumes the code in the same SQLite transaction; concurrent exchanges have one winner. Replay returns 409, expired proof 410 and other invalid proof 400. Failed database access returns 503. A response lost after consumption does not make a code reusable: check the authenticated receipt, then restart sign-in if that receipt is missing or names another request.

The existing loopback host restrictions still apply to local-code and no-auth development installs, except that a local-code install also answers at its `[site] public_hostname`, where the codes are refused. No-auth approval names the configured local user and still requires an explicit CSRF-protected action; an ambient local-mode API identity is not proof of a completed handoff. Plaintext localhost is not a discovery destination for the generic iOS app.

## iOS sign-in by QR code

A user already signed in on another device can sign in the app without typing an address or a password. Settings > Devices > Add a phone shows a QR code holding a five-minute, single-use code and the installation's address; the app scans it, checks the server, and signs in as that user. The code replaces only the browser half of the sign-in above: the app still sends a challenge, and the exchange and receipt are the same routes.

| Route | Contract |
| --- | --- |
| `POST /istota/api/mobile/pairings` | Signed-in session and origin check. Mints a code for the session's user, sign-in method and credential epoch; returns `{id, payload, server, expires_in: 300}`. At most three live codes per user (429). 503 when neither `[site] public_hostname` nor `hostname` gives a public HTTPS address. |
| `GET /istota/api/mobile/pairings/{id}` | The caller's own code only. Returns `{status}`: `pending`, `signing_in`, `connected`, `expired` or `cancelled`. |
| `DELETE /istota/api/mobile/pairings/{id}` | Origin check. Cancels a live, unspent code; 204 either way. |

The app spends the code at `POST /istota/auth/mobile/pair`, in the handoff table above. The server keeps only a digest of each code, and a password change, "Sign out everywhere", or disabling the identity kills a code not yet spent. The payload format, the reader's rules and the test vectors are in [mobile pairing, version 1](../../reference/protocols/mobile-pairing-v1.md).

## Email login

The login page has password and email-code forms whenever email is enabled. Asking for a code opens a pending sign-in tied to that browser: the browser keeps a secret in its session, and the emailed 6-digit code works only together with it. The code is valid for 10 minutes by default and dies after five wrong guesses. Asking again from the same browser retires the earlier code only once a new one is sent, so a request over the mail budget leaves the last code working. Wrong codes are also capped at 20 per address per day across every browser, because anyone can ask for a code for any address; `istota auth sign-in-code` clears that cap. The mail carries no link, so opening it in another app or on another device changes nothing, and the iOS app's sign-in completes in the app. The code sits in the subject and on its own line, which lets Apple's one-time-code autofill offer it from Mail. Enrolment and reset links set a password and sign in on submission, with default lifetimes of seven days and one hour. Anonymous reset links and sign-in codes share a send budget of three mails per address per hour and return the same page for unknown, disabled and throttled addresses. Passwordless identities can sign in by code; they are not incomplete accounts.

A sign-in sets a second signed cookie, `istota_known_browser` (`webui/known_browser.py`): user ids with the credential epoch each signed in at, for at most five users and 400 days. It authenticates nothing. A request that carries a current entry for the user it is about is counted under that user's own budgets in `web_auth_attempts` (kinds such as `email:known_browser`, keyed by user id), with the limits of the shared ones and without the per-client one. There is one such budget for each user, whichever browser asks, so more cookies add no attempts. An epoch change ends the entry, and logging out does not. A password change in Settings renews it in that browser.

Every sign-in result logs one line, `sign_in method=… outcome=… client=… user=…` (`_log_sign_in`). A sign-in from a browser with no current entry writes a `task_alert` and sends a mail (`_announce_new_browser`), unless it is the user's first, which `web_auth_browser_watch` records. With `auth_new_browser_code` on, a right password in such a browser answers `code_required` instead of a session and opens a code sign-in with budgets that only a right password can spend.

The Security card in Settings has "Sign out everywhere" for every sign-in method. Where email sign-in is enabled and the user has an email identity, it also has the login address and password, whether they signed in by email or through Nextcloud. Password users supply their current password to change it; the change signs out every tab and device, including the caller. Passwordless users see a set-password link. Attaching an identity, changing its email or password, disabling it, and signing out everywhere revoke the user's existing sessions, including Nextcloud sessions. Epochs start with a random generation and then increase, so deleting and recreating an identity cannot revive old cookies. Removing an identity retains a session generation in `web_auth_retired_epochs`, so earlier Nextcloud and legacy cookies stay revoked; a fresh Nextcloud login uses that retained generation. Signing out everywhere without an identity advances the same row. Database read errors fail closed. Removing an authentication method rejects sessions minted by that method. Active streams repeat the checks and close after revocation.

The cookie carries a session id and the time of the sign-in. Logging out writes the id to `web_auth_ended_sessions`, and the session check refuses it, so a copy of the cookie ends with the browser it came from. Every answer signs the cookie again for seven days, a public page's too. `_SessionAge`, just inside the session middleware, therefore takes the sign-in out of a session older than `auth_session_max_days` before any route sees it. A cookie from a release that stored no sign-in time counts from its first request.

Logging out is a POST to `/istota/logout` with a matching Origin. A GET with that Origin does the same, for the iOS app, which sends one from native code. A browser puts no such Origin on a GET, so a link or an image that points there ends nothing: it redirects to the app, or to the sign-in page when nobody is signed in. The Log out button loads that address after its POST, because the Mac app takes the load as the user's wish to stay signed out.

The admin Users pane can create a profile, attach or change a login email (in the per-user editor), send invitation and reset links, disable login and remove an identity. Setting a login email takes a step-up (`admin_identity_change`): the acting admin's own password or a mailed code, so an admin with no email identity uses `istota auth add` instead. Creating a user refuses an ID that has a profile or an identity, and takes the same step-up for an ID that the admins file or `config.toml` already names. The address that a change replaces gets a mail about it, whoever made the change. The pane has no action that sends a sign-in code, because a code only works in the browser that asked for it. It refuses disabling or removing the last enabled administrator identity, even with Nextcloud also enabled. The operator CLI remains the recovery authority and can override that protection. Disable blocks both email and Nextcloud login for that identity. Removing an identity blocks email login and revokes its sessions, but leaves Nextcloud login possible if that method is enabled. Nextcloud-only profiles have "Sign out everywhere", and no disable control until an email identity is attached. New users can sign in immediately, and the scheduler picks them up within one tick.

Run `istota doctor --only web.auth` for method source, hostname, mail configuration, identity counts, admin allowlist, proxy IP throttle and session-secret checks. Mail configuration checks do not send a probe. The IP verification budget is inactive while `web.trusted_proxy_hops` is zero. A positive value selects the client address from the forwarded chain; only enable it when the backend cannot be reached around those proxies. Every per-address budget counts an IPv6 client by its /64 network, the least that a provider hands to one customer, and an IPv4 client by its address. Mails that name the client show the full address. The reset form has a budget of its own with the limits of the password one, so a user who has used up their password attempts can still ask for a link. Four password checks run at once and 32 more can wait. Past that, a sign-in gets the answer of a wrong password and costs no attempt, and a password link answers that it is unavailable and stays valid.

The shipped proxies suppress access logs for `/istota/auth/set-password`, `/istota/secret` and `/istota/public/api/`, whose calls carry the same tokens in their query or body; both web launchers disable uvicorn access logs. The same holds for `/istota/relics/`, where a home-screen icon's address carries its device's launch key, and for `/r/`, where the path is the whole credential. An outer proxy must do the same or omit query strings, since the token grants access. nginx applies a location's log settings only once it has picked the location, so the server's own access log uses a format without the URL, and each location whose URL may be logged names the full format. `tests/test_nginx_request_limits.py` holds every location to one or the other. Authentication pages are not cached and send no referrer. Every signed-out page is a page of the web app and needs JavaScript. `["none"]` is reserved for the direct `istota serve` loopback launcher without a public reverse proxy; the stack and direct uvicorn refuse it.

## How Nextcloud authentication works

1. User visits `https://{hostname}/istota/` and is redirected to `/istota/login`
2. Istota redirects to Nextcloud's OAuth 2.0 authorization endpoint (`{oauth2_provider}/index.php/apps/oauth2/authorize`). On a local install whose callback is at its other loopback name, the browser goes to `/istota/login?go=1` there first (`_nc_authorize`), since the state cookie has to be where the callback is
3. User authenticates with their Nextcloud credentials (or is already logged in)
4. Nextcloud redirects back to `/istota/callback` with an authorization code
5. Istota exchanges the code for an access token; NC inlines `user_id` in the token response, so identity is known without a second round-trip
6. Token retention follows `web.token_storage`: ephemeral discards it; encrypted retains it with the web-only token key. The cookie carries the user, the authentication method and epoch, a session id and the time of the sign-in.
7. If the username exists in `config.users` (or auto-seeds a `user_profiles` row), a signed session cookie is set (7-day expiry, renewed on use once the cookie is an hour old, up to `auth_session_max_days`)
8. Subsequent requests validate the session's age and id, its method and any attached email identity, including its disabled state and credential epoch

If the token response doesn't include `user_id` (older NC versions or custom auth backends), istota falls back to fetching identity from the OCS userinfo endpoint with the bearer token before discarding it.

Users not in the config are refused even if they have a valid Nextcloud account.

A callback that fails does not 500. Every failure (a state mismatch, a declined authorization, an unreachable provider, an identity that cannot be confirmed, a user who is not configured) redirects (302) to `/istota/auth/error` with a fixed code in `reason`, and that page says what went wrong and offers to try again. A monitor sees 302 and then 200. Nothing derived from the provider or an exception reaches the browser. Logging out is confirmation-gated in the UI — the logout and menu icons sit side by side and are small on a phone, so a mistap is easy.

The stack's nginx is the only listener, and it already routes `/istota/` and keeps `/istota/auth/set-password`, `/istota/secret`, `/istota/public/api/`, `/istota/relics/` and `/r/` out of its access log. A reverse proxy of your own in front of it (`proxied` ingress) forwards the whole hostname, and needs the same access-log exclusion for those five, or no query strings in its logs: `/istota/public/api/` is where the signed-out pages send their tokens. It should also cap request bodies on `/istota/public/api/` and `/istota/auth/` at a few tens of kilobytes, as the stack's nginx does (32k and 8k, with 128k for `/istota/public/api/credential-link`), because those are posted without a session. Locations with a large cap set `proxy_request_buffering off`, so the app sees an upload while it arrives: a client that stops halfway is a `ClientDisconnect` inside the route, and a body with no declared length arrives chunked. The stack's web process (`webui/stack_app.py`) wraps the app in `DrainRefusedBody`, which reads and drops the rest of a refused upload for up to 10 seconds so that nginx passes the refusal on. See [How to set up ingress and TLS](../../how-to/operate/set-up-ingress-and-tls.md).

## The admin's user editor

**Fields set by the deployment are locked.** Every field an `istota user ensure --managed` call sets for a user shows "Set by deployment", cannot be edited, and is refused with 409 by the API. The user's own `/settings` page shows the same fields as "Set by your administrator". `istota user ensure --name <id> --seed` hands them back to the web UI. The [Ansible management role](../../how-to/operate/manage-a-vm-with-ansible.md) passes `--managed` for a user whose inventory entry sets `managed: true`.

**Addresses and numbers belong to one user.** An email address, SMS number or WhatsApp number that another user already holds is refused, and the refusal names that user. An address counts as held when it is in another user's email addresses or is their login email. A duplicate stored before this check is not refused on resubmit, and `istota doctor --only users.email_address_uniqueness` lists any that remain. A user editing their own addresses on `/settings` gets the same refusal without the holder's name.

**Saves take effect without a restart.** The scheduler, the web app and the SMS webhook re-read user profiles within a few seconds of a change, so a new address or number routes mail and texts on the next scheduler tick.

Every admin save logs one `admin_user_update` line with the admin, the user and the field names, never the values. A refused collision logs `admin_user_conflict` with its kind (email, SMS or WhatsApp) and no value or holder.

## Caching and the service worker

The UI ships a favicon, an Apple touch icon and a web app manifest, so adding it to a phone's home screen gives the Istota mark rather than a screenshot of the page, and the browser chrome takes the colour of the theme you picked in the app rather than the system's. A service worker is registered **only inside the iOS shell**, where it is what lets a cold launch with no connection reach the cached rooms and transcript; SvelteKit's own registration is off (`kit.serviceWorker.register = false` in `svelte.config.js`) and `routes/+layout.svelte` registers it behind `isNativeShell()`. An ordinary browser gets none of it, deliberately: hashed assets are cached for a year and everything else revalidates, so a continuously deployed app can never leave a browser pinned to a shell whose chunks the server has since deleted. The app registers the worker on shell versions from 0.10.0 up to, not including, 0.12.0; later shells do not, so they need a connection to start. When a new build lands, a toast offers a Reload rather than reloading under you — it also re-checks when you return to the app, since a suspended one stops polling.

The manifest asks for a portrait orientation. The layout is a single column with a docked composer, and landscape leaves too little height once the keyboard is up. That request only binds an Android home-screen install: iOS ignores the manifest key (the native shell locks iPhone to portrait itself, and leaves iPad free to rotate), and an ordinary browser tab cannot be locked at all.

### Response headers

`src/istota/webui/response_headers.py` puts the browser policy on every answer of the web app and of the setup server, and leaves alone a header that the answer already has.

| Answer | Header |
|---|---|
| All, except the plain-text 500 of an unhandled error | `Content-Security-Policy: frame-ancestors 'self'`, `Referrer-Policy: same-origin`, `X-Content-Type-Options: nosniff` |
| The signed-out pages | `frame-ancestors 'none'`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store` |
| A download | `Content-Security-Policy: default-src 'none'; sandbox` |
| `/istota/api/`, where the route sets none | `Cache-Control: private, no-store` |
| `/istota/_app/immutable/` | `Cache-Control: public, max-age=31536000, immutable`, and never a session cookie |
| The other files of the bundle | `Cache-Control: no-cache` |

The API sends a JavaScript file as `application/octet-stream`. Map requests and the video players in feeds send Istota's address as the referrer, because some of those hosts ask for one.

Each built page also carries a script policy in a `<meta>`, written by SvelteKit from `web/csp.js`. Scripts come from the bundle, or are inline ones named by their hash. Frames are the app's own and the YouTube and Vimeo players, and forms go to the app. `npm run build` checks the scripts of every page against its policy (`web/scripts/check-csp.mjs`). The policy does not limit pictures, media, styles or the hosts a page connects to, since feeds and map styles name any host. A site served at the root through `SITE_DIR` gets no header and no policy from the app.

## Chat tasks and rooms

A sent message becomes a `source_type="web"` task with `output_target="web"`. It is an interactive task — it loads conversation context, the room's `CHANNEL.md`, and the `guidelines/web.md` channel guidelines. Because `web` is a stream surface, the result and progress are not pushed anywhere; they live in the `task_events` log, which the `/api/chat/tasks/{id}/stream` SSE endpoint tails.

The live view streams:

- **Tool use** — a single activity chip showing the latest call and how many there have been; expand it for the whole list, each description in full and the running call marked while the turn is live. A `!steer` note is a block of its own, where the model got it.
- **Real reasoning** — the model's thinking surfaces as its own activity-chip segment.
- **Answer text** — streamed token-by-token, by the native brain and by the Claude Code brain (through `--include-partial-messages`). Short lead-in narration ("Let me check…") is held back by the narration gate (`scheduler.stream_text_gate_chars`) so it can't leak into the answer area.

If the SSE stream falls back to polling, the client recovers without flashing an error; a terminally-failed task surfaces a terminal frame instead of hanging on "Working…".

Deleting a room is a hard, token-scoped cascade across the room's tasks and their `task_events`, its messages and stars, its membership, read-state, policy and binding rows, and `channel_sleep_cycle_state`, plus a best-effort removal of the `Channels/<token>/` workspace folder. The room's rows in the memory index, and every member's copies of its turns, go first, in the same transaction.

**You are told, once, where it matters.** A warning in the band under the app bar reads "Offline — messages will send when you’re back" for as long as the app cannot reach your server. It appears once a gap has lasted three seconds, or at once when the device reports no network, and goes two seconds after the server answers again. It sits there rather than on the composer, because it is a statement about the app rather than a caption on the text box — and the band floats over the page, so the conversation is as long with no connection as with one. It is not an ordinary toast either: it stays for as long as it is true rather than expiring after a few seconds, which for something you cannot act on is the whole difference. If something else needs reporting it steps aside and comes back once that has been read. What decides it is what requests actually did, not what the browser thinks of its network interface — a captive portal that answers every request with its own login page reads as offline, because your server was never reached.

## The live room stream

The per-task stream above only ever covers a task the client itself started. Everything else — a turn that arrived from Talk, a routed alert, an unread badge, a room renamed on another device — comes over a second SSE endpoint, `GET /istota/api/chat/stream`.

One connection per open tab carries **every room you are a member of**, so room switching is a client-side filter and background rooms get real content rather than a periodically refetched count. It tails the canonical `messages` store, cursored on `messages.id`: because a turn writes its rows whether or not anyone is watching, a Talk turn that starts and finishes in a fraction of a second is still delivered — timing stops mattering.

Frames are `message` (one history-shaped row plus its room), `gap` (the delta was too large to replay — reload instead), `room` (a rename / model / effort change, or a room appearing or disappearing), `message_deleted`, `working` (the tasks of other members that are running in your rooms), and a periodic keepalive comment.

A member cannot follow another member's task, because its steps are for the person who asked. The `working` frame is what a client shows in its place: the bot is working on that turn, with no steps, until the answer arrives as a `message`.

Deletions need a cursor of their own. The stream is cursored on `messages.id`, and a deleted row is gone — it cannot carry a frame — so removals are recorded in a small ledger with its own monotonic id, and the `message_deleted` frame carries that cursor in its payload rather than as the SSE id. The client passes it back as `since_deletion_id`, on the polling fallback as well as the stream; without it, reconnecting after a delete would quietly bring the message back. Ledger rows are pruned after 30 days.

Recovery is split between the two ends, because neither can see the other's variable: the server decides on **cost** (a row cap and a byte budget — an assistant row carries its full tool trace, so row count alone measures the wrong thing), the client on **age** (past about a minute of silence it has probably missed state the stream does not carry, such as a star toggled elsewhere). Both converge on the same routine — reload the room list and the open room, then adopt the server's cursor.

If SSE is unavailable (a buffering proxy, say), the client falls back to polling `GET /istota/api/chat/events`, the same snapshot-endpoint pattern the task stream uses, and periodically re-probes the stream. The admin dashboard reports the number of live room-stream connections.

## Notifications

This page is about the **inbox**: `notifications/store.py`, the `notifications` table, and the bell. It is not `notifications/delivery.py`, which is **delivery** — the dispatcher that sends a message out over Talk, email or ntfy.

Raising a notification does both, and they are separate: a row is written to the table, and separately the text fans out through the delivery layer. A user with no alerts channel loses nothing, because the bell is always there. A push that failed to send leaves the row untouched.

**A suspended cron job is tracked by its suspension, not by whether it is enabled.** `CRON.md` owns the `enabled` flag, and auto-disable after five failures never writes it: the scheduler records the suspension in `auto_disabled_at`, which the file cannot express and the CRON.md sync never touches (see [two kinds of off](jobs.md#two-kinds-of-off)). The row closes when the suspension is lifted: a successful run, `!cron enable`, or an edit in CRON.md to what the job dispatches. A module job is the exception below.

**A module job (`_module.*`) closes on a successful run, not on its suspension being lifted.** The scheduler retries a suspended module job about once an hour whether or not anything was fixed, so a lifted suspension says nothing there. The row stays open across those retries, and a later suspension bumps it rather than pushing again: one push per outage. It shows the error stored when it was raised, since the retry clears the job's own. A module job failing for a reason you can act on also raises a source of its own: a dead Garmin credential raises `connected_service`. A module job never raises `job_failure`.

**A `task_alert` the model wrote itself comes in three grades, and only two of them interrupt you.** `security` and `action_needed` are written to the panel *and* pushed. `note` is written and never pushed: info severity, no action chip, closed on the first render. It is also the fallback, so the two loud grades have to be named — an unrecognised type, or an alert with no `type` key at all, is a `note`. That direction is deliberate: a grade that interrupts somebody is not reachable by saying nothing.

### How an item closes

Five ways, and the first is the one that normally happens:

1. **The producer closes it** when it closes the object. Approving a confirmation, sending a draft, reconnecting a service, reviewing a panel.
2. **The liveness backstop.** Every time the panel opens, each open row is re-checked against the thing it is about. An item answered over Talk, by email, or by timeout is found already handled and marked stale. This is why a question answered on another surface can never sit in the panel looking unanswered.
3. **Seeing it**, for fire-and-forget rows.
4. **Dismiss**, on every row whose view does not withhold it. A view withholds it where its own actions close the row either way, and while a held mail is being sent. **Dismiss all** closes the rows on screen that can be dismissed and do not need action.
5. **Age**, for fire-and-forget rows nobody ever rendered — see retention below.

The backstop is a backstop. Every producer closes its own rows; the re-check exists so that nothing depends on a producer having remembered to.

### Delivery postures

The inbox does not change how anything is routed. A row is written; separately, the text goes out through the same Talk / email / ntfy dispatcher as before. Which destinations that reaches is unchanged — see [delivery routing](../../reference/delivery-routing.md).

**A confirmation's push goes to ntfy and email only.** A question waiting for your approval is already in a room: your private chat, the web room you asked it in, the Talk room, or the alerts room as the email gate's own prompt. Its push therefore skips every destination with a room behind it (Talk and web, and SMS and WhatsApp, which record the push in your phone room), so the same question never lands in a second room. If your alert routing names neither ntfy nor email, the question is not pushed, and the bell row stands. A question that is in no room is pushed to your whole alert routing instead: one asked about a shared room when you have no private chat, and an email gate prompt that could not be delivered.

What varies is whether a producer sends at all, and that is decided per producer rather than per source:

- **Write and deliver** — most sources. A dead Garmin credential delivers because the wiped credential takes the sync job with it, so nothing would ever notice again.
- **Deliver only where nothing else alerts you** — a relay question. One that went to your room pushes; one that went to WhatsApp or SMS is written and not pushed, since the message on your phone already is the alert. The pushed text never contains the question.
- **Write, never deliver** — a draft lab panel. The producer is the upload handler and you are looking at the review screen it just returned you to, so pushing "lab results are waiting" at that moment is a notice about something you are in the middle of doing.
- **Deliver to ntfy and email only** — the note about an email thread when your private chat is web-only. The note is already in a room, so its one push skips every destination with a room behind it, as a confirmation's does. A Talk or WhatsApp private chat gets the note as a post and no bell row.
- **The producer keeps its own send** — the DMARC canary, the mail throttle, the expired-confirmation notice. Each has its own delivery window already and stamps the row rather than sending twice.

### Rendering

Titles and bodies carry text somebody else wrote — an email subject, a sender's name, a value parsed out of a mail header. Two rules follow, and both are enforced rather than assumed:

- **Every field renders as text, never as markup.** There is no HTML injection point anywhere in the feature. Formatting characters are stripped from titles; bodies keep their line breaks and every character that cannot make a link, a code span, raw HTML or a table, because deleting more corrupts what the text says.
- **Every link and every action target is checked against an allowlist** — a relative in-app path and nothing else — at the moment it is rendered, on both the server and the client. A resolver that builds one path wrongly has its whole view downgraded rather than just the bad field.

Keys are bounded on every axis they are built from, so a value an attacker chooses cannot mint one durable row per value, each firing a push.

### Accounts with several readers

An account that nobody signs in to can answer to a user or a group ([email internals](email.md#accounts-nobody-reads)). It still has one row for each thing. The routes ask `keepers.accounts_kept_by` whose rows the reader sees beside their own, and pass them to `list_open`, `counts`, `dismiss` and `mark_seen` as `accounts`.

- Each account is scanned by itself and renders at most 20 rows (`KEPT_RENDER_MAX`), questions first, so a flood there costs the reader's own rows nothing.
- Being seen closes no row that has other readers. Dismiss closes it for all of them.
- `keepers.view_for_keeper` takes out every link and every action whose route does not accept a keeper. What is left, an answer to a question or a held reply, shows the whole text it approves.
- Approve and Decline carry a digest of the question (`confirmations.question_digest`) and Send one of the reply (`drafts.review_digest`), and the route answers 409 when it changed.
- A row whose key starts `mail-quiet:` is listed and left out of every count and push.

`send_notification` sends an alert of such an account to each keeper by their own routes, and `push/dispatch.py` does the same on phones. Both carry a title and a pointer to the bell, since the row can hold a stranger's mail.

### Counting

The retention windows, the 500-row scan ceiling and the panel's 50-row page are constants in the code. The bell polls every 30 seconds from whatever page you are on, backing off after repeated failures. On a page that already holds a room's event stream open, the count also rides that stream, so an item parked while you are reading a room lights the bell in about a second rather than up to thirty. That fast path is an optimization, not the contract: turning the room stream's tick off (`room_stream_room_check_seconds = 0`) leaves the 30-second poll doing the job.

## Push

Registration needs the iOS app at 0.12.0 or newer, and there is no button for it: the iOS permission is the only switch. After you sign in, the app asks once whether Istota may send notifications, unless the server sends none. While they are allowed, each launch checks that the server holds a current registration for the device and registers it again when there is none, when it was made by an older app version, or when it needs to enroll again. The settings card marks the device you are on. To stop notifications on that device, turn them off for Istota in iOS Settings; the card links there when they are off, and the device is registered again when you come back with them allowed. Remove is for other devices, such as a lost phone; a removed device that is still signed in registers again the next time the app is opened on it. Older apps show a line asking for an update. APNs accepting a request does not establish that iOS displayed it: notification settings and focus modes can suppress it.

Logging out removes only the device registration made in that session, and only while it still belongs to that account and registration generation. Another device or a newer registration is kept. Enrollment is persistent: cookie expiry alone does not remove it, and a browser cannot identify a registration from a different or expired session. Use device removal to revoke those registrations. The sender rechecks the enrolled authentication method and credential epoch against the same account rules as web sessions before each send. Disabled accounts, revoked credentials and unavailable authentication methods stop delivery; email/local-code accounts also require an identity and profile. Nextcloud follows its existing session rules, including support for accounts without a local email identity. Registrations from before this auth binding was introduced require registration again. APNs detects invalid tokens, not application logout; a request already in flight cannot be recalled.

The preference APIs are available in browsers too. `GET /push/categories` lists the live source registry with server-owned labels. `PUT /settings/profile` accepts `push_inbox_categories` as an object of registered source IDs and booleans; `{}` restores all categories. `PATCH /chat/rooms/{id}` accepts `push_notifications` as `default`, `alerts`, `badge` or `off`, after checking your handle ownership and current membership. `GET /notifications/count` keeps its ordinary counts and adds `push_badge`. The dispatcher and test-send command use the same filtered calculation. The native app reads that filtered total on every route, preserves it across partial live updates, and refreshes it after reads, saved preferences and a return to the foreground. A failed count fetch keeps the previous badge; an offline launch does not assume zero. These preferences also round-trip through settings plans and snapshots, with the usual managed-field restrictions.

### Private push

With `[push] content = "private"` and a signing key (from `istota push keygen`; on the stack from `istota-stack push-key create`, or the management role's `istota_push` task where the role manages the stack), no notification the installation sends puts its text or routing where Apple can read it. What each device receives depends on how it enrolled:

- **Private previews:** a device that enrolled a device key (iOS 17 or newer, on a shell that supports it) gets the title, body and tap target encrypted to that key and signed by the installation. The phone decrypts the preview itself, with no network request. Apple delivers the fixed alert described in the next item, and the phone replaces it with the decrypted preview.
- **Private, no preview:** every other device gets a fixed alert, the bot's name and "You have new activity.", with no preview and no tap target. That covers iOS 15 and 16, older shells, and a device enrolled before the signing key was replaced, until it enrolls again. A private installation never falls back to a plaintext preview.

What Apple still sees: when each notification is sent, its size rounded up to one of four padding sizes (two for version 2, below), the badge count, the device token, and opaque identifiers that change with the signing key. It does not see room names, room tokens, notification IDs, routes or account names. Badge-only updates are the same as on a standard installation, since they carry only the count.

If the signing key goes missing or cannot be read, the dispatcher logs one warning and sends every device the generic alert until it can read the key again, so phones still hear that something arrived and badges stay current. No text is sent in that time, and no preview is recovered later. A device whose stored key cannot be used records `private_payload` as its last error and the other devices are still sent. Switching back to `content = "legacy"` returns every device to plaintext previews, and is the operator's choice. The wire format is [private push v1](../../reference/protocols/private-push-v1.md).

A device can enroll for [private push v2](../../reference/protocols/private-push-v2.md) instead, which encrypts with a hybrid of ML-KEM-768 and X25519, so a preview recorded today stays closed to a future quantum computer. Direct and relay delivery both offer it. Each device keeps the version it enrolled with, and a device enrolled for version 2 is never sent version 1.

### Relay delivery

With `[push] delivery = "relay"`, the installation sends every push through a push relay instead of to Apple directly, and needs no APNs key and no HTTP/2 library of its own. The relay holds the APNs key for the app and forwards only what the installation has already sealed. Relay delivery is private push only: it requires `content = "private"`, a signing key, and an `https://` `relay_url` such as `https://relay.example.com/istota`.

When a phone enables notifications, the app enrolls with the relay and hands the installation a route and a send capability for that one device. When the app's device token changes, the relay keeps the route and the app registers again under the new token; the installation then removes the registration under the old token, without revoking the route. That holds across accounts too, when another user signs in on the phone: the registration has to present the send capability the old row holds, and one that names another account's route with a different capability is answered 409. The installation keeps the capability in a file of its own, mode 0600, in the push credentials directory, `push/relay` beside the framework database (`/data/db/push/relay` on the stack). The database holds the file name, never the capability. Devices on iOS 15 or 16 cannot enroll a device key, so on a relay installation they get no push at all.

What the relay sees: when each notification is sent, the sealed envelope (padded, signed, encrypted to the device), the badge count, and the route, which it maps to the device token. It cannot read the title, the body or where a tap leads. Apple sees what it sees for any private push.

Each push is one request to the relay, and nothing is resent. If the relay is unreachable, busy or rate-limiting, that alert is lost and the device stays registered; the next one goes as usual, and the badge catches up with the next badge update. If the relay says a device's route has expired or was revoked, or the installation finds its credential file missing, the device is marked as needing to enroll again and is skipped until the app is next opened on that device, which enrolls it again. A device enrolled under an older signing key gets badge updates but no alerts, since the relay forwards only sealed envelopes; Settings → Notifications shows it as needing to enroll again too. If the relay reports the device itself invalid, as Apple reports an uninstalled app, the registration is removed.

Removing a device, signing out of the session that registered it, or a new enrollment that replaces a device's route also revokes the old route at the relay. The request does not wait for the relay: the route is queued in the same database write that removes the device, and the daemon sends the revocations with its push sweep, up to 20 at a time. A revocation the relay does not accept is retried with a growing delay, starting at 30 seconds and capped at six hours, or longer when the relay asks for that; after seven days it is dropped and the route lapses when its lease ends. The capability file is deleted once its revocation is done or dropped. `istota doctor --only push.relay` warns when revocations have been waiting for more than a day, and counts devices that need to enroll again.

There is no fallback between relay and direct delivery; which one an installation uses is the operator's setting. A device registered before a switch to relay delivery has no route, so it is marked as needing to enroll again. After a switch back to direct delivery, devices marked that way are sent to directly again, and a route removed later is still revoked at the relay that issued it, which the installation records with each route. With push turned off on a relay installation, registering a device says that notifications are off on this server.

## Search

A chat result can load older history in one request and mark the message in the transcript. One jump can load at most 2,000 durable rows, including system notes. A target beyond that range leaves the room selected and reports that it is too far back to open. You can still read its snippet in Search. A message deleted since the search may no longer be locatable.

Memory files open only when the file viewer can serve the path for your account. An unavailable file remains a readable search result without an action. Search does not scan arbitrary workspace files or search their filenames.

A source that times out or fails shows **Couldn't search** beside its name; the other sources still return their results. A network failure leaves the query in the dialog so that the next edit can retry.

There are no new settings. Search reads each source's existing store. Transcript and feed indexes are updated with inserts, edits and deletions. The first database upgrade rebuilds those two indexes from existing rows; other sources do not copy their content into a central index.

The API is `GET /istota/api/search`. It uses the signed-in user's identity and accepts `q`, comma-separated `sources`, `limit` and `offset`. Queries are capped at 200 characters and eight parsed terms. The default view returns up to five results per source; a selected source returns twenty in the dialog. API limits are 1–25 results and an offset of 0–500.

Chats, feeds and indexed memory ignore common accent differences, so `cafe` can match `café`. Location ignores case and accents too, including letters such as `ł` and `ß` that have no accent to drop, so `lodz` finds `Łódź` and `strasse` finds `Straße`, and the matched letters are marked in the original spelling. Places whose name matches every word come before places matched only by category or notes, and an exact name match comes first. Relics match the same way, the last saved first: the user's own by title and name, those shared with them by the title they are served, dated when they were first shared. Case folding for the other smaller SQLite sources is ASCII-only: `ÉTÉ` need not match `été`. A continuous run of CJK characters is one token in the full-text indexes; a substring of that run will not match. Try a complete word or a different source when these limits affect a query.

The dispatch rules are in `.claude/rules/search.md`.

## API routes

A request body under `/istota/api/` may be at most 1 MB. The uploads, and the routes that carry a file's text, are listed in `LARGE_BODY_ROUTES` in `webui/app.py` and read their body under a limit of their own. See [Upload limits](../../reference/stack.md#upload-limits).

| Route | Purpose |
|---|---|
| `/istota/login` | The sign-in page: the enabled login methods, password and email-code forms (GET); `?go=1` starts Nextcloud sign-in, and `?next=` names where to land after it, as a key of `_POST_LOGIN_TARGETS` or a relic's |
| `/istota/auth/sign-in-code` | The page to enter an emailed code (GET) |
| `/istota/auth/reset` | The page to request a password-reset link (GET) |
| `/istota/auth/set-password` | The enrolment or reset page for an emailed link (GET) |
| `/istota/auth/local` | The Mac app's sign-in page, which reads the one-use code from the URL fragment (GET; `local_code` only) |
| `/istota/auth/error` | Where a failed Nextcloud or Google sign-in ends, with a fixed `reason` code the page words (GET) |
| `/istota/secret` | A [secret link](../../reference/credentials.md#secret-links)'s page: a credential to enter, a Google account to connect, a held mail to review, a scheduled job's network requests to approve, a relic to open on one device or a relic to share; the token in the query is the authority, with no login (GET) |
| `/istota/google/connected` | Where a Google connection started from a link ends (GET) |
| `/istota/public/api/` | The JSON calls of the pages above, with no login and no access log: `context`, `sign-in`, `sign-in-code/request`, `sign-in-code`, `reset`, `set-password`, `local-sign-in`, `mobile-approve`, `secret-link`, `credential-link`, `google-link`, `draft-review`, `job-approval`, `relic-device`, `relic-share`. A POST needs a matching Origin and the page's CSRF token |
| `/istota/api/account/password` | Change password and end every session (POST) |
| `/istota/api/account/sign-out-everywhere` | End every session of the caller (POST) |
| `/istota/api/admin/users` | List users, or create one with a profile and an email identity (a step-up proof for an ID that already carries access) |
| `/istota/api/admin/users/{user_id}` | One user's settings (GET, PATCH); remove an email identity (DELETE); action suffixes: invite, reset, disable, logout-all (POST) |
| `/istota/api/admin/users/{user_id}/identity` | Attach or change the login email, with a step-up proof (PUT) |
| `/istota/api/admin/users/{user_id}/whatsapp/reset` | Forget the enrolled WhatsApp identity, keeping the number (POST) |
| `/istota/api/admin/briefings` | Every personal and group briefing's definition and state (GET); `/{kind}/{id}/hold` and `/resume` (POST) and `/{kind}/{id}` with the typed name and a step-up proof (DELETE), where `kind` is `personal` or `group` |
| `/istota/api/admin/network` | Sites users asked for, the allowed and blocked ones (`sites`), the users and recent decisions (GET); `/requests/{id}/approve`, `/requests/{id}/deny`, `/sites` and `/sites/remove` (POST) |
| `/istota/callback` | Token exchange + identity resolution |
| `/istota/logout` | End this session (POST). A GET does so only with this install's Origin, for the iOS app; any other only redirects |
| `/istota/api/me` | User info, features and the reading preferences |
| `/istota/reconnect` | Connects Nextcloud again for a signed-in user (GET). With no session it goes to `/istota/login?next=nextcloud-connect`; a Nextcloud sign-in there is the connection, any other comes back here |
| `/istota/google/connect` | Google OAuth initiation (separate, for the gws skill). With no session it goes to `/istota/login?next=google-connect` and comes back here after the sign-in |
| `/istota/google/callback` | Google OAuth callback |
| `/istota/api/google/status` | Google connection status |
| `/istota/api/google/disconnect` | Remove Google tokens |
| `/istota/api/feeds` | Native feeds module (per-user SQLite) |
| `/istota/api/money/*` | Money module (ledger, transactions, invoicing, work entries, invoicing config) |
| `/istota/api/briefings/*` | Briefings module (reader, archive, blocks/sources editor, shared blocks) |
| `/istota/api/location/*` | Places CRUD, pings, trips |
| `/istota/api/health/*` | Stats, panels, biomarkers, encounters, diagnoses, immunizations, Garmin sync, settings |
| `/istota/api/garmin/*` | Garmin connected-service auth (status, connect, MFA, disconnect) + GPS track import; shared by Health and Location |
| `/istota/api/chat/config` | Chat limits + streaming intervals |
| `/istota/api/settings/*` | Per-user preferences, connected services, per-module settings |
| `/istota/api/settings/chat-network` | Sites the user's own chats may reach: approved, each with whether an admin blocked it, waiting and recently denied (GET); `/requests`, `/requests/{id}/withdraw` and `/remove` (POST) |
| `/istota/api/settings/reading` | The [reading preferences](../../reference/web-interface.md#reading-preferences): `font`, `size_percent`, `spacing` and `width` (GET); some or all of them, answered with the whole record (PUT). A value outside the lists is a 400 with its field |
| `/istota/api/settings/nextcloud-sharing` | The user's calendars and address books at the bot's share level (GET); set levels, judged by a re-read (PUT) |
| `/istota/api/settings/nextcloud-token` | Disconnect Nextcloud (DELETE); `?unshare=true` removes the bot's shares first and keeps the token if any remain |
| `/istota/api/admin/*` | The other admin pages, for admins only: stats, logs, one task's events, the doctor checks, configuration and its change requests, connections, browsers, scheduled jobs, `traffic` and `i18n` |
| `/istota/api/chat/rooms` | Room CRUD (list/create); the list has the caller's archived rooms too, with `archived: true`, `archived_at` and no counts; `PATCH /chat/rooms/{id}` renames and changes per-user settings, among them `archived` and `listed` (an email thread only; any other room is 400); `DELETE` deletes the room, takes the caller out of it or archives it for them (`hide`), as its `removal` says |
| `/istota/api/chat/rooms/{id}/promote` | Create a Talk conversation for a web-origin room and bind them, or replace a binding whose conversation was deleted |
| `/istota/api/chat/rooms/{id}/email-grants` | An email thread room's [grants](../../reference/messaging/email.md#people-cleared-for-a-thread) (GET), with the idle days and the caller's sending policy; `DELETE /chat/rooms/{id}/email-grants/{address}` revokes one (204). The thread's host only: anyone else, and any other room, gets 404 |
| `/istota/api/chat/rooms/{id}/read` · `/chat/rooms/read-all` · `/chat/read-seen` | Mark read cursors; `read-seen` takes the message ids seen in All, Unread and Starred |
| `/istota/api/chat/rooms/{id}/messages` | Message history + send. A send into an email room is 409 `read_only`, and one into an archived room is 409 too. A send may carry `about_room: <token>` to link the turn to an email thread with no note to reply to; a link that fails its checks is 400 and creates no task |
| `/istota/api/chat/messages` | Cross-room message query |
| `/istota/api/chat/messages/{id}/star` · `DELETE /chat/messages/{id}` | Star / delete a message |
| `DELETE /istota/api/chat/tasks/{id}/answer` · `/question` | Delete the half of a finished turn that has no message id, such as a failed or cancelled answer. The caller's own turn only (404 otherwise); 409 while it runs |
| `/istota/api/chat/stream` · `/chat/events` | Room-level event stream and snapshot |
| `/istota/api/chat/commands` | The `!command` catalogue for the composer |
| `/istota/api/chat/files` | One file from a place the caller can open (`?path=`): their home, a linked folder, a current room's or group's folder. The path is the workspace path, `/Users/alice/report.csv`; one that begins with the workspace mount is read as the same file |
| `/istota/api/chat/tasks/{id}/stream` | SSE stream of a task's events (tool use, text deltas) |
| `/istota/api/chat/tasks/{id}/events` | Snapshot of a task's events |
| `/istota/api/chat/tasks/{id}/confirm` · `/cancel` | Confirm / cancel a chat task. Confirm takes an optional `{"room": <token>}`; a relay question, room post or guest proposal needs the private room showing its preview |
| `/istota/api/chat/tasks/{id}/retry` | Re-run a failed or cancelled task (POST, `{"mode": "retry"}` or `"resume"`); a refusal is 409 with the message `!retry` gives |
| `/istota/api/search` | The search dialog's query; see [Search](#search) |
| `/istota/chat/r/{room}` · `/istota/chat/r/{room}/t/{task}` | Deep link from a notification: redirects to that room (and task) for a member, else to the chat page |
| `/istota/api/chat/attachments` | Attachment upload (multipart, one file per request). `?room=<id>` names the room it is attached in. An incognito room keeps it in its own folder |
| `/istota/api/chat/voice` | The iOS app's voice task: one recording (multipart `file` and `client_msg_id`) sent into the user's default room as an attachment-only message. Takes the session or a device token with the `voice` scope; a retry under the same key answers 200 with `replay: true` and stores nothing |
| `/istota/api/workspace/files` | One text file in My files for the Files editor (GET); save it against the revision it was read at (PUT). A changed file is a conflict, not an overwrite |
| `/istota/api/workspace/notes` | Create a quick note in the quick notes folder (POST; the session or a device token with the `notes` scope; a retried `client_note_id` replays the stored path); replace one (PUT; session only) |
| `/istota/api/relics` | The caller's relics with the devices and shares of each, and `shared_with_you`, those of others that open for the caller (GET). `DELETE /relics/{id}` removes one with its saved data and devices, `DELETE /relics/{id}/devices/{device_id}` one device, and `POST /relics/{id}/device-link` makes a one-use link for a new one. `/relics/{id}/share` reads, makes and ends its share. The GET also has whom the caller may pick (`options`), and the POST needs every field: `digest`, `version`, `days`, `link`, `users`, `groups` and `entries`. A refusal is 409 with a code: `changed`, `missing`, `no_key`, `no_address`, `no_audience`, `too_many_readers` or `unknown_reader`. `GET /relics/{id}/source` is its HTML as text. Anybody else's relic is a 404, and so is every route while `[relics] enabled` is off |
| `/istota/relics/{id}/` | A relic's viewer, for its owner's session, a device they let in or a signed-in user they share it with, else one 404 page for every reason (GET). Below it: `document`, the relic's own HTML, served to the viewer's frame alone; `version`; `manifest.webmanifest`; and `data`, what the page saves (PUT). Without access, `version` and `data` answer 401 to a browser with no session and 403 `no_access` to one with a session. `data` answers 403 `apart` to a reader whose entries are kept apart. `/istota/relics/preview/{key}/` is the page a live share link is about. `.claude/rules/relics.md` has the rules |
| `/r/{token}` | A relic with a public link, for anyone who has it, with no login and every cookie taken off the request (GET). `/r/{key}/document` is its HTML, under a key made from the token |
| `/istota/api/devices` | Every phone holding a credential for the user, once each, plus location trackers (GET); mint or replace this device's token, returned once (POST); `DELETE /devices/phones/{device_id}` revokes every token a phone holds, `DELETE /devices/{id}` one token, and `DELETE /devices/self` the calling device's own, on its bearer alone |
| `/istota/api/mobile/pairings` | Mint a QR sign-in code for the iOS app (POST); `GET /mobile/pairings/{id}` its status, `DELETE /mobile/pairings/{id}` cancels it; see [iOS sign-in by QR code](#ios-sign-in-by-qr-code) |
| `/istota/api/notifications/count` | Bell badge: `{"open": N, "actionable": M}`. Plain SQL, no resolver pass — the layout polls it every 30s from every route |
| `/istota/api/notifications` | The panel's rendered rows plus `total_open`; `?filter=` and `?limit=` |
| `/istota/api/notifications/{id}/dismiss` | Close one row. Another user's row is a 404, never a 403 |
| `/istota/api/notifications/dismiss` | Close several rows at once. The body carries the same pairs as `seen`, and a row bumped since the fetch stays open. Answers `{"dismissed": N}` |
| `/istota/api/notifications/seen` | Mark rendered rows seen. The body carries `(id, updated_at)` pairs, so a row bumped between the fetch and the POST is stamped but not closed |
| `/istota/api/map/basemap` | The resolved map tile spec for this user — style URLs and attribution, never a bare key. Reads the same resolver as doctor's `web.basemap` check, so the check cannot pass while the map is blank. See [`[web.map]`](../../reference/configuration/core.md#webmap) |

The SvelteKit build is served as static files for all other `/istota/*` paths.

## Tables

| Table | Role here |
|---|---|
| `web_auth_identities`, `web_auth_retired_epochs` | Email identities with their credential epoch, and the epochs of removed ones |
| `web_auth_ended_sessions` | Ids of sessions that logged out |
| `web_auth_tokens`, `web_auth_sign_ins`, `web_auth_step_ups` | Digests of enrolment and reset links, pending code sign-ins, and confirmations of sensitive actions |
| `web_auth_attempts` | Attempts, for the limits |
| `web_mobile_auth_requests`, `web_mobile_pairings` | The iOS app's sign-in in progress |
| `push_devices` | Registered phones, with the sign-in that registered each |
| `device_tokens` | Tokens for notes, voice and location |
| `web_chat_rooms` | A user's handle on a room: colour, push mode, whether it is listed |
| `notifications` | The rows behind the bell |

Column-level detail is in [database](database.md) and `schema.sql`.

## Where the code lives

| Module | Owns |
|---|---|
| `webui/app.py` | The routes, sessions, chat and the streams |
| `webui/auth.py` | Email identities, passwords, links and epochs |
| `webui/chat_files.py` | Which files chat serves |
| `notifications/store.py`, `sources.py`, `resolvers/` | The inbox |
| `notifications/keepers.py` | Who reads and answers for an account nobody signs in to |
| `notifications/delivery.py` | Sending a message out |
| `push/` | Registration, dispatch, badges, Apple and the relay |
| `search/` | The search dialog's sources |
| `workspace/` | The Files page |
| `web/src/routes/` | The pages |

The reasoning behind each rule is in `.claude/rules/web-ui.md`, `web-chat.md`, `notifications.md`, `push.md` and `search.md`.
