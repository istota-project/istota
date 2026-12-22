# WhatsApp

Istota can receive requests and send final replies over WhatsApp, through one of two adapters. One WhatsApp number. You can send text and photographs; replies come back as text.

**`baileys`** is the default. It holds a WhatsApp Web session paired to a phone, the way a linked desktop client does, so there is no Meta account, no per-message charge, no 24-hour window and no template. It runs a small Node sidecar beside Istota and is paired by scanning a QR code. WhatsApp does not sanction this outside its Business API, so it carries risks the Cloud adapter does not — see "The trade Baileys carries" below.

**`whatsapp_cloud`** is Meta's hosted Cloud API, used directly rather than through Twilio, 360dialog or another Business Solution Provider. It is the sanctioned path. It needs a Meta business account and business verification, it is metered, and a free-form reply is only allowed inside 24 hours of the user's own message.

Your one-to-one WhatsApp chat has a room, on either adapter. The first message you send creates a room named WhatsApp, which you can rename; later messages keep using it. The chat is recorded there: your messages, the answers, confirmation exchanges including button presses, the replies to `!commands` you send, and scheduled jobs and alerts sent to you on WhatsApp, including ones whose send was blocked by a closed window, the budget or an opt-out. Within a minute of the room being created, Istota copies your earlier messages and their answers into it, and the assistant recalls memories from those earlier messages there.

In web chat the room is marked with a chat-bubble icon and is read-only: there is no composer, and a question waiting for your confirmation says to reply on WhatsApp. Your own messages show as yours, with a "Sent on WhatsApp" line. Nothing written into the room is ever sent to WhatsApp unless it was addressed to WhatsApp on purpose, so reading the room in web chat costs nothing and opens no window. A reminder or scheduled job you ask for on WhatsApp is sent to WhatsApp and also recorded in the room. The room is never chosen automatically as your default web room. Deleting the room also deletes the WhatsApp task history from before it existed, and is refused while a task from that history is still running or waiting for an answer; your next message then creates a new, empty room. The room has one reader: web chat refuses to add anyone else to it. A **group** the bot's number is in is a separate room on the Baileys adapter, and it is read-only in web chat too: a message sent from web would reach nobody in the group, so you write in the group on WhatsApp. Its waiting questions can still be answered from web chat, and it can still take members (see [Groups](#groups)).

Both adapters handle private text messages, photographs, voice notes and audio files, and the STOP, START and HELP keywords. On Baileys a GIF is handled too (see [GIFs](#gifs)). Documents, other video, stickers, contacts, locations, reactions, edits, deletions, calls, Flows and payments are not handled: an unsupported message gets one fixed reply asking for text, and nothing is downloaded. Confirmation questions carry Yes and No buttons on Cloud and arrive as plain text on Baileys; either way a typed `YES` or `NO` answers them, and so does `!confirm <id> yes|no`. A typed `YES` or `NO` answers only a question asked in the chat. So does an answer in your own words, in any language ("tak", "go ahead"), while the question is still the last thing in the chat: a small model reads your message and nothing else, never the question, and with two questions waiting it lists both rather than guess. A scheduled job whose room is your WhatsApp chat puts its question in the notifications bell rather than the chat, so a bare answer leaves it waiting and the reply names the `!confirm <id> yes|no` that answers it. A task that held an email is followed by a notice with a one-use review link, and your first reply to a notice for one draft can send or discard it in your own words (see [answering a held draft](email.md#answering-a-held-draft)).

## Choosing an adapter

|  | `baileys` | `whatsapp_cloud` |
| --- | --- | --- |
| Account | a phone with WhatsApp, scanned once | Meta business portfolio, WABA, business verification |
| Cost | none | per Meta's pricing; see below |
| Reply window | none | 24 hours from the user's last message |
| Templates | not applicable | one approved utility template, under paid mode |
| Receives over | a Unix socket from its own Node sidecar | a signed HTTPS callback at `/webhooks/whatsapp` |
| Extra process | the sidecar (the `whatsapp-baileys` container) | none; the `web` service serves the callback |
| Sanctioned | no | yes |

Set it in `[whatsapp] provider`. A deployment runs one adapter at a time and there is no failover between them.

**Write `provider` explicitly.** An existing Cloud configuration that names no provider keeps working — Istota reads a `[whatsapp]` block carrying a WABA id, a phone number id or one of the three credentials as a Cloud deployment — but a config written today should say which adapter it means.

## The trade Baileys carries

Baileys speaks WhatsApp's Web protocol as a linked device. That is not a supported automation interface, and three consequences follow.

**Account ban risk.** WhatsApp can and does ban numbers it reads as automated. Use a number dedicated to Istota, do not send in bulk, and treat the account as expendable rather than as one you cannot lose. A ban takes the number, not just the session.

**Protocol breakage.** WhatsApp changes the Web protocol without notice, and the adapter stops working until the library releases a fix. The library version is pinned in the sidecar's `package.json` and installed from its lockfile, never from whatever npm serves at start-up, since the sidecar holds the whole account. Recovering from a break means moving the pin.

`istota doctor --only whatsapp.baileys_release` compares the pin with the npm registry and warns once a newer release on the same major line has been out for more than 14 days, naming both versions. A release candidate counts only while the pin is one. When the registry cannot be reached it reports the pinned version and says so. To move the pin, run `scripts/bump-baileys.sh <version>` in a checkout: it updates `package.json` and `package-lock.json` together, runs the sidecar's tests, builds the sidecar image and checks that the library loads in it with every function the sidecar uses. It refuses anything but an exact version of 7 or later and commits nothing. Review the change, merge it, and run `istota-stack update`. If the deployment's config sets `[whatsapp.baileys] library_version` (on the stack, `/srv/app/istota/config/config.toml`), clear it or set it to the new version, since `whatsapp.baileys_bridge` warns while it differs from the pin. The script names any config on the machine it runs on that sets it, but cannot see the VM's.

**The device unlinks.** WhatsApp drops a linked device after a long stretch with the phone offline, and the session can also end if you unlink it from the phone. Istota notices: sends refuse rather than silently dropping, `istota doctor --only whatsapp.baileys_bridge` fails, and an alert goes to the admins off the WhatsApp surface.

Recovery is a re-pair, and it needs the old credential moved out of the way first. The file left on disk names a device WhatsApp has unlinked, and the library reads it as a registered account and tries to log in with it rather than offering a code — so every restart is refused and no QR is ever drawn. Under systemd that is a restart every thirty seconds, for as long as it takes somebody to notice. See "Re-pairing" below: from Admin, Connections it is one click, and from a terminal it is `istota whatsapp pair --reset`.

Until somebody does that, the sidecar keeps starting, is refused, and exits. It spaces those attempts out rather than making one every thirty seconds: no wait on the first, then 30 seconds, 5 minutes, 15, 30, an hour, counted in `logout-backoff.json` inside the session directory. Each attempt is a login against a number WhatsApp has already unlinked, which is exactly the kind of client behaviour the paragraphs above are about, so leaving an unlinked session running for a week is no longer expensive. Re-pairing is not slowed by it — the wait ends as soon as the credential is replaced.

If that counter cannot be written, or cannot be read back on the next attempt, it cannot advance — so the wait holds at five minutes rather than dropping back to none. A read-only directory, a full disk and a counter file the sidecar cannot read all do it. `istota doctor` says so on the same line that reports the unlink, since the sidecar's own warning about it goes into a log file inside the directory it cannot write. Fix that before re-pairing, or the new session inherits the same retry rate.

**Another client using the same session.** If a copy of the session directory is started somewhere else, WhatsApp closes one connection each time the other logs in (status 440 in `sidecar.log`). The sidecar waits 30 seconds after each such close instead of reconnecting at once. After five in ten minutes it stops reconnecting, refuses sends, and the admins get one alert naming the cause. It then tries again after 15 minutes, and after an hour twice more. A try that stays connected for five minutes ends the outage. If the other client is still there after the last try, the sidecar gives up, a second alert says to re-pair from Admin, Connections, and `istota doctor --only whatsapp.baileys_bridge` fails with the same instruction. If you do not know what the other client is, remove the old device under Linked Devices on the phone before re-pairing: a re-pair creates a new device and does not revoke the copied credential. The run is kept in `connection-replaced.json` inside the session directory, so restarting the sidecar does not make it reconnect early. A `creds.json` changed by anything other than the sidecar ends the run.

**The session stays closed.** WhatsApp can refuse every connection while the device is still linked. On 2026-12-01 it stopped accepting the WhatsApp Web version the library reported, and closed every connection with status 405 for most of a day. The sidecar now reads the current version from WhatsApp Web before it connects, and reads it again after a 405. Any close it reconnects from is retried after 3 seconds, then on a doubling wait up to five minutes (30 seconds up to 15 minutes for a 405), until a connection stays open. When the paired session has not been open for 15 minutes, the admins get one alert off the WhatsApp surface and `istota doctor --only whatsapp.baileys_bridge` fails. The alert is closed when the session opens again. `sidecar.log` in the session directory records each close with its status code. Do not re-pair for this: the session is still linked, and a re-pair would move a working credential aside. If the refusals continue after the sidecar has read the current version, a newer library release is needed, which `istota-stack update` installs once a release carries it.

None of that applies to the Cloud adapter, which is why it stays available. If you cannot afford to lose the number or the surface, use Cloud.

## Re-pairing

A paired session can be replaced from the running deployment. No SSH, no `systemctl`, and nothing to stop.

Open Admin, Connections. The WhatsApp card says where the link stands and carries one control:

- **The session is unlinked.** One click, no typed confirmation. There is nothing working to lose, and this is the case the flow exists for.
- **The session is working, unsettled, or not readable from the web process.** No re-pair button on the card. A separate control below it asks you to type a phrase first, because the same sequence disconnects a link that may be fine. Where the web app and the scheduler are separate processes, as the stack's `web` and `daemon` containers are, the web process cannot read the live link at all, so this is the control you get there — including for a first-ever pairing, which from outside is indistinguishable from a working session.

What happens next takes a minute or so. The request is written to the database, and the scheduler picks it up on its next poll. It waits for a connected sidecar, asks that sidecar to stop, and moves the session directory aside only after the link drop its own request caused — which is the evidence that nothing else is writing the directory. The sidecar restarts, finds no credential, and WhatsApp offers a code. The card draws it, redrawing about every twenty seconds as WhatsApp rotates it. Scan it from the phone's Linked Devices screen and the card goes green. An admin notification records who re-paired and when.

Three things to know before pressing it:

**It spends one sidecar restart, and spends it at the request rather than at the result.** On an unlinked session that costs nothing — the sidecar was already restarting on a loop, and this ends one cycle a few seconds early. On a working session it is a real reconnect, which is what the typed confirmation is about. If the sequence then aborts (the sidecar ignores the request, say), the restart has already been spent and the message says so.

**The window lasts five minutes and closes for good.** Nothing scanned, and the session stays unpaired with the old credential already moved aside. Ask again rather than expecting the old session back, or put the old one back with `istota whatsapp restore-session` below. A second re-pair inside ten minutes is refused, naming the minutes left: repeating it is churn against a link WhatsApp watches.

**A scheduler restart during the window is survivable.** The sidecar is a unit of its own and keeps offering codes, so the next scheduler picks the window back up from the database and the card carries on drawing — one poll interval, then up to twenty seconds for the next code. You do not have to start again. On a host whose deploy cron restarts services on every commit this used to be the common way a re-pair failed.

**The old session is kept, not deleted.** It moves to a timestamped sibling of the session directory — `whatsapp-baileys-session.20260101T120000Z` beside `whatsapp-baileys-session` — so a session that turned out to be merely unreachable has lost no keys. Nothing sweeps those, deliberately: each is a full-account credential and a timer that deletes one is a credential-destroying automatic path with no operator present. Remove them by hand once the new session works. `istota doctor --only whatsapp.baileys_session` counts them and reports their permissions, so the accumulation is visible rather than quiet.

From a terminal the same flow is `istota whatsapp pair`. With a bridge already running it writes the same request the web card writes and then draws each code in the terminal; with no daemon running it starts a sidecar of its own, which is the first-ever pair on a checkout. `--reset` is what reaches the destructive half in either mode, and in attach mode it asks for the same typed phrase the web control does. A first pairing in attach mode, which is the case on the stack, needs `--reset` too: without it the request is refused as a live session.

### Putting an old session back

`istota whatsapp restore-session` moves an archived session back to the live directory. Use it when a re-pair was aimed at the wrong session, or when a window closed unscanned and the session it replaced was working.

Stop the Istota daemon and any sidecar unit or compose service first: the command refuses while a bridge is answering its socket, and it cannot tell whether a separately-run sidecar is holding the directory. Then:

```bash
istota whatsapp restore-session --list     # what is there, and which hold credentials
istota whatsapp restore-session            # the newest archive holding a session
istota whatsapp restore-session --date 20260101T120000Z
```

Nothing you could want is deleted. A live directory holding a session is moved to a timestamped sibling of its own and the command prints both paths, so a restore aimed at the wrong stamp is undone by running it again against the parked one. The empty directory a failed re-pair leaves behind is removed rather than filed, so it does not accumulate as an archive beside the real ones. If the live directory holds a working session the command asks for the same typed phrase the re-pair control does; if it holds only that empty directory, it asks for nothing.

It also clears any pending pairing request, because leaving one open would have the next scheduler pick it up and open a pairing window over the session you just restored.

Start the services again afterwards. If WhatsApp has unlinked the restored device, `istota whatsapp pair --reset` pairs a new one.

### A code in a browser is a credential in a browser

A WhatsApp pairing code is a full-account credential: whoever scans it becomes a linked device on the number, with no second factor and nothing the account holder is shown. Rendering it into the admin UI puts that credential in a browser, so a cross-site scripting hole in the admin UI during an open pairing window is account takeover rather than a defacement.

Four things bound it and none of them removes it. The window is admin-initiated and never ambient, so an unpaired deployment publishes nothing. It expires after five minutes. The code is rendered server-side as an image and never reaches the browser as text, so it is in no JSON response and no JS string. And it lives on disk in a 0600 file rather than in the database, so a nightly backup of the framework database never captures one.

An operator who judges that trade differently sets `pairing_enabled = false` under `[whatsapp.baileys]`. The pairing routes then answer 404, the Connections card says pairing is switched off here, and re-pairing goes back to being a terminal operation — `istota whatsapp pair` still works, since that switch governs the web routes alone.

## Setting up Baileys

You need a phone with WhatsApp on the number Istota will use, a host with Node, and the sidecar's dependencies installed.

1. Set `provider = "baileys"` and `enabled = true` in `[whatsapp]`, and `business_phone_number` to the number in E.164 form. Nothing else is required; `[whatsapp.baileys]` defaults are fine.
2. Stop the Istota scheduler, **and any sidecar running as a unit or compose service of its own**. Two Baileys clients against one session directory corrupt it, and Istota can only detect one of the two. This is the first-pair procedure on a host with nothing running yet; on a host where the deployment is already up, pair from Admin, Connections or with `istota whatsapp pair --reset` instead and stop nothing.
3. Install the sidecar's dependencies: `npm ci` in `docker/whatsapp-baileys/`.
4. Run `istota whatsapp pair`. It draws a QR code in the terminal — nothing to install, and the code is redrawn each time WhatsApp rotates it, which is every twenty seconds or so. On the phone, open WhatsApp, go to Linked Devices, and scan.
5. When pairing reports the session is ready, start the scheduler and whatever runs the sidecar. **The daemon spawns no sidecar by default**: with `[whatsapp.baileys] sidecar_command` empty it only listens, which is what a deployment running the sidecar as its own unit or compose service wants. Set `sidecar_command` if you want the daemon to spawn it instead.
6. Check it: `istota doctor --only whatsapp.` should report `whatsapp.baileys_session` ok. The bridge check answers only inside the process holding the bridge, so read `whatsapp.baileys_bridge` from the admin Health pane rather than from a shell.
7. Bind a user and message the number from their phone.

The paired session lives in `whatsapp/whatsapp-baileys-session` beside the framework database, unless `[whatsapp.baileys] session_dir` says otherwise. The session directory is 0700, owned by the account the daemon runs as, and Istota refuses to start the bridge against a directory belonging to anyone else. The `whatsapp` directory also holds the sidecar's socket and the media staging directory; on the stack it is the `whatsapp` volume, and it is the only thing the sidecar container mounts. An install from before this layout kept all three directly beside the database: the daemon moves them in once, the first time it starts the bridge, and the sidecar does not start until that has happened. If the move cannot finish, the old files stay where they were, the daemon logs `whatsapp.state_move_failed` with the reason, and WhatsApp stays down until it is fixed and the daemon restarted; `istota doctor --only whatsapp.baileys_session` fails while the move is pending. Once moved, the old copies beside the database are deleted, so a rollback to a release from before the move starts unpaired: copy `whatsapp-baileys-session` back out of the `whatsapp` volume into `/data/db` before starting the older release.

**That directory is a full-account credential.** Whoever has it can send and read as the paired number, with no second factor. There is no revocation short of unlinking the device from the phone. Back it up the way you would back up a private key, or not at all.

## What the Cloud adapter costs

Meta charges nothing today for a service message sent inside the 24-hour window that opens when a user writes to you, and charges per delivered message for templates. Meta has announced a change for 1 October 2026: each business phone number gets 1,000 free service messages a month and later service messages become billable, and a utility template sent inside an open service window becomes billable too. Prices vary by the recipient's market and Meta can change them. See [Meta's pricing page](https://whatsappbusiness.com/products/platform-pricing/) and the [October 2026 pricing documentation](https://developers.facebook.com/documentation/business-messaging/whatsapp/pricing).

Going direct avoids a provider markup and a monthly BSP fee. It does not make production messaging free.

Istota's Cloud default is free-biased, which is not the same as free. In `billing_policy = "free_guard"` it sends no templates, caps its own service-message attempts at `monthly_service_attempt_limit` per calendar month, and blocks every later send the first time a delivery callback says a message was billable. Three things that cap cannot see:

- messages sent from a WhatsApp Business app sharing the number through coexistence;
- messages sent by another application against the same WABA;
- a pricing rule Meta changes after this was written.

So the cap is conservative only when the business number is dedicated to Istota. The default of 900 leaves headroom below Meta's announced 1,000 for that reason, and the headroom is a margin rather than a guarantee.

The cap bounds **service attempts alone**. Under `allow_paid`, template sends are bounded by nothing local. That asymmetry runs the wrong way at the boundary: with the service cap spent, an open window (the cheapest send there is) is refused while a closed window still bills a template. `istota doctor --only whatsapp.billing` reports both counts so the volume is visible.

None of this applies under Baileys. The billing check skips itself there, because there is no circuit, no spend and no cap to report.

## Three Cloud operating modes

**Test.** Meta's test phone number, up to five allowed recipient numbers, and the dashboard's temporary token, which expires after 24 hours. Good for a local round trip and nothing else. The test number is not an operational service and is not a permanent free-tier entitlement.

**Free-biased production.** A registered business number, `billing_policy = "free_guard"`, no templates, the 900-attempt local cap and the billable circuit breaker. This is the Cloud default and the shape most personal deployments want.

**Paid production.** A registered business number, `billing_policy = "allow_paid"`, a payment method in Meta, and optionally one approved utility template so a result can still reach the user after the 24-hour window closes. Set `monthly_service_attempt_limit` to your own budget, or `0` for no local cap.

## Meta setup

Portal labels move; these are the steps as of writing.

1. Sign in with a Meta developer account and create or select a Meta business portfolio.
2. Create a Business app and add the WhatsApp product. Let the setup flow create or attach a WhatsApp Business Account (WABA).
3. For development, use the test phone number the flow provides and add your own number to its allowed recipients. Note the temporary token for a short local test.
4. For production, register a business phone number and complete whatever Meta asks of your account: SMS or voice verification, display-name review, business verification, a payment method, and app publication or review. A number dedicated to Istota is the simplest shape and the only one the local cap is conservative about. Coexistence with an existing WhatsApp Business app may be available; treat it as a paid shape, because messages the app sends never pass through Istota's ledger. A personal WhatsApp account is not silently converted into a business one.
5. Create a system user, assign it the app and the WABA, and generate a long-lived token with `whatsapp_business_messaging`. Add `whatsapp_business_management` only if you want the opt-in live readiness reads. Do not grant `business_management`.
6. In the app's WhatsApp configuration, set the callback URL to `https://assistant.example.com/webhooks/whatsapp` and the verify token to whatever you put in `verify_token`. Save, then subscribe the app to the WABA and to the `messages` webhook field.
7. If you need proactive delivery, create one utility template whose body is fixed text around a single parameter, get it approved in the exact language you will configure, and enable paid mode. Keep a copy of the approved body text: Istota's renderer has to be checked against it, and Meta rejects a parameter that does not fit.

Meta's own references: the [Cloud API collection](https://www.postman.com/meta/whatsapp-business-platform/documentation/wlk6lh4/whatsapp-cloud-api), the [webhook payload reference](https://www.postman.com/meta/whatsapp-business-platform/folder/tduohwq/webhook-payload-reference), and [subscribing an app to a WABA](https://www.postman.com/meta/whatsapp-business-platform/request/c1ai24q/subscribe-to-your-waba).

## Configuration

```toml
[whatsapp]
enabled = true
provider = "baileys"            # or "whatsapp_cloud"
business_phone_number = "+15551234567"
group_bare_file_hold_seconds = 30  # see Groups; 0 answers a bare file at once
catch_up_after_seconds = 600       # see Operations; 0 answers each late message alone

[whatsapp.baileys]
session_dir = ""                # defaults beside the database
library_version = ""            # checked against the sidecar's pinned version
sidecar_command = ""            # empty: the daemon listens and spawns nothing
pairing_enabled = true          # false: the pairing routes 404, terminal only
pairing_window_seconds = 300    # how long a pairing window stays open
pairing_relay_path = ""         # defaults beside the database
restart_interval_seconds = 0    # how long your supervisor takes to restart the sidecar
```

The last four are the re-pairing flow's. `pairing_relay_path` is where a code crosses from the process holding the sidecar to the process serving `/admin`; the default sits beside the framework database at 0600, and where the database sits in the workspace it resolves off the workspace root instead, since there the two are one directory and the workspace is readable from inside a task's sandbox. A window is refused outright where the resolved path would still land inside a sandbox-bound directory, and the card says which setting to change.

`restart_interval_seconds` is a declaration rather than a control: it tells Istota roughly how long your supervisor waits before restarting the sidecar, and the only thing it changes is how long the card waits before saying the sidecar has not come back. Compose leaves it `0`, because Docker's backoff is not an interval; `0` means undeclared and a fixed 30-second allowance is used.

The Cloud adapter's own settings sit in their own block, and are read only under `provider = "whatsapp_cloud"`:

```toml
[site]
hostname = "assistant.example.com"

[whatsapp]
enabled = true
provider = "whatsapp_cloud"
business_phone_number = "+15551234567"

[whatsapp.cloud]
waba_id = "100000000000001"
phone_number_id = "100000000000002"
access_token = "..."
app_secret = "..."
verify_token = "..."
graph_api_version = ""
business_timezone = "America/Los_Angeles"
request_timeout_seconds = 10
billing_policy = "free_guard"
monthly_service_attempt_limit = 900

[whatsapp.proactive_template]
enabled = false
name = ""
language = "en_US"
```

**The Cloud keys used to sit flat on `[whatsapp]`, and that spelling still loads.** A flat block carrying a `waba_id`, a `phone_number_id` or one of the three credentials and no `provider` key is read as a Cloud deployment with those values nested, so an existing configuration keeps working unchanged. Moving them under `[whatsapp.cloud]` is safe on its own — the same rule reads the nested block — and writing `provider = "whatsapp_cloud"` beside them is clearer. The flat spelling will be removed.

`waba_id` and `phone_number_id` are the decimal ids from the app's WhatsApp product page, not phone numbers. An event carrying any other WABA or phone number id is refused. `graph_api_version` empty follows the version the installed PyWa release pins; set a `v25.0`-style value only for a controlled migration. `business_timezone` is the IANA zone the monthly cap's calendar month is computed in.

`business_phone_number` is required under Cloud, where the account is configured by hand, and optional under Baileys, where the paired session carries its own number. Set it anyway if you want to enroll a user who has not written in yet: it is what Istota addresses a first message to.

`enabled = true` with a malformed provider, id, number, timezone, policy or limit fails the config load, and only the active adapter's settings are checked — a Baileys deployment is not asked for a WABA id. The three Cloud credentials never fail the load: they are reported by `istota doctor` and refused at send time, because a config may leave them empty on purpose and supply them through the environment.

The full setting table is in the [configuration reference](../reference/configuration/messaging.md#whatsapp).

## Identity and enrollment

The durable identity is never the phone number. On Cloud it is the sender's business-scoped user id (BSUID), because a WhatsApp user with a username may have no phone number in the payload at all. On Baileys it is the JID, WhatsApp's own `<number>@s.whatsapp.net` address. Either way, a recycled number must never take over an existing Istota principal.

Enrollment is an operator action, and on both adapters it starts from a number:

```bash
istota user ensure --name alice --whatsapp-number +15551234567
istota user ensure --name alice --whatsapp-bsuid US.1234567890
istota user ensure --name alice --whatsapp-number +15551234567 --whatsapp-bsuid US.1234567890
istota user ensure --name alice --reset-whatsapp-identity
istota user ensure --name alice --clear-whatsapp
```

The bootstrap number is used for the first binding and as an outbound fallback. On the user's first authenticated message Istota latches the adapter's own identity onto the binding — the BSUID under Cloud, the JID under Baileys — and from then on that is what identifies them. `--whatsapp-bsuid` is the Cloud escape for a user with a username and no reachable number; there is no matching flag for a JID, because a Baileys user always has a number.

The binding records which adapter established the identity, and an inbound message from the other adapter never resolves through it. A message arriving from an adapter that is not the configured one creates no task at all.

That binding is a credential. Whoever holds it can create tasks, run commands and answer that user's pending WhatsApp confirmations as them. Meta's signature proves which account sent the webhook, never that the same person still holds the line, and Baileys has no signature at all — what it has is a local socket only the daemon can open. Change or clear the binding when a number is lost, transferred or recycled.

Changing the bootstrap number discards everything learned about the previous holder, including the opt-out and the 24-hour service window, so Istota cannot free-form message a stranger who never wrote in. `--reset-whatsapp-identity` clears the learned identity for both adapters and keeps the number; `--clear-whatsapp` removes the binding. If a bootstrap number matches a user whose stored identity for that adapter is a different one, Istota refuses the message, creates no task and raises one operator alert off WhatsApp.

`istota user ensure` masks what it prints. `istota user show` returns the complete values, and is the private operator surface for that.

## Routing

Use a bare `whatsapp` destination. `whatsapp:+15551234567` is refused, so routing cannot become an arbitrary-contact send API; a bare `whatsapp` always resolves through the addressed user's current binding, read immediately before the send.

`all` and `both` are unchanged. Enabling the transport adds no WhatsApp delivery to a route somebody set up before it existed. `talk,whatsapp` and `all,whatsapp` work.

## Separate task messages

You can ask Istota in a web or Talk conversation to send a separate message to your own WhatsApp. The task's final answer stays in its original conversation. Once the message is queued, a later task failure does not retract it. Queued means waiting for an attempt, not delivered; a timeout may leave its status uncertain, and Istota will not automatically send it again.

The task skill exposes `whatsapp send --request-key KEY "text"` and `whatsapp status REQUEST_ID` through `istota-skill`. There is no recipient argument: the message goes to your own binding. Request keys are scoped to the user and task: retrying identical content returns the original request, while changed content needs a new key. Text is limited to 2,000 characters. `--file PATH` adds a picture from your own workspace, sent as described in [Receiving a picture](#receiving-a-picture). Opt-out, Cloud windows and budgets apply, and a changed binding blocks a queued message.

Questions to another user of the installation, which can travel over WhatsApp among other routes, are [relay questions](../reference/relay.md). A WhatsApp question is answered by quoting it or with `!relay reply RELAY_ID text`, and STOP still blocks all WhatsApp delivery, relay questions included.

## Giving Istota a password

Do not paste a password, API key or token into a WhatsApp chat: the message passes through WhatsApp's servers and lands in Istota's history. Ask Istota to store it instead, and it sends you a one-use link to a form on your Istota's own web address, where you type the value. Asked in a WhatsApp group, the link comes to your own WhatsApp chat with Istota, never to the group. Asked in your one-to-one chat, it comes back to this chat. Each use of a link is confirmed with a notice, which comes here when your notifications are routed to WhatsApp. How the links work, what they refuse and how to tell one from a phishing message are in [Secret links](../reference/credentials.md#secret-links).

## The 24-hour service window (Cloud only)

Meta allows a free-form service message only within 24 hours of the user's latest message. Istota keeps a five-minute safety margin, so its local window is open while `now` is before `last_user_message_at + 23h55m`. Meta stays authoritative and can still refuse a send the local state allowed.

Outside the window there are two outcomes. In `free_guard` the send records `window_closed`, makes no API call and raises an operator alert off WhatsApp; the completed task is still readable through the task tools. In `allow_paid` with a template configured, one approved utility template carries the result in its body parameter. Istota never sends a generic wake-up template that leaves the answer stranded until the user replies, never infers a category, never substitutes a language, and never creates or submits a template.

A confirmation question is an interactive message, and Meta caps an interactive body at 1,024 characters rather than the 4,096 a plain text message allows. Istota sizes the question to whichever limit applies. Behind a template, where quick-reply buttons are not available, the question is still answerable: a typed `YES` or `NO` resolves it, and so does `!confirm <id> yes|no`.

Baileys has no window and no interactive message, so a reply goes out whenever the task finishes and a confirmation question gets the full text budget.

## Delivery, and what "sent" means

For ordinary task replies, Istota sends at most one WhatsApp message per logical response, rendered to the adapter's limit with a truncation note rather than split into several messages. A row is written before the network call, so a timeout can never become a second send.

Acceptance is not delivery on either adapter. Task and operator views distinguish accepted, sent, delivered, read, failed, window closed, budget exhausted, billing blocked, opted out, unconfigured and delivery unknown. A definite rejection is `failed`. A failure that may already have been accepted — a timeout, a dropped socket — is `unknown`, and Istota never retries it: a duplicate private answer is worse than a visible unknown state. A failure alert goes out with WhatsApp removed from its route, so a broken surface cannot report itself through itself.

STOP opts the binding out after one acknowledgement, START re-enables it, and HELP sends one fixed explanation. An opt-out survives an adapter switch.

## Sending a photograph

Take a photograph of a receipt, a letter, a whiteboard or a screenshot, send it to the number, and Istota sees it. The image reaches the model as pixels and as text read out of it, which is the same pipeline a Talk attachment goes through, so asking "what does this say" or "file this" works the way it does anywhere else.

The caption is the request. Whatever you type under the photograph is the prompt, and it is ordinary text in every other respect: `STOP` as a caption opts you out, a caption starting with `!` runs the command, and a caption of `YES` answers a confirmation question that is waiting on you. Send a photograph with no caption and Istota looks at it and answers.

A copy lands in your own Istota folder, under `inbox/`, the way an email attachment does. That is where the task reads it from, and it is the receipt you photographed kept where you can find it again.

JPEG, PNG, GIF, WebP and HEIC are read. An iPhone photograph works: HEIC is converted before the model sees it. What decides the format is the file's own bytes rather than its name or the type the sender's phone declared, so a file that is not really an image is refused rather than decoded. One image may be up to 16 MB; a larger one, or a download that fails, gets a reply asking you to send it again, which is deliberately a different sentence from the one an unsupported message type gets.

One image per message. Video other than a GIF, documents and stickers are still refused. A photograph sent as a *document* rather than as a photo is refused with them, because Istota reads the message type before it reads the file.

Nothing is downloaded for a sender Istota does not recognise, for a message it has already handled, or for somebody who has sent STOP. On Meta's Cloud adapter that means no request is made at all; on Baileys the sidecar has already fetched the file by then, and Istota deletes it without copying it anywhere.

## Sending a voice note

Record a voice note, or forward an audio file, and Istota answers what was said. The file is copied into `inbox/` like a photograph, and the task is the same one a voice memo recorded in web chat produces: its text is "Voice message (see attached audio).", and the recording is transcribed before the model sees the request, so the model, memory and conversation search all work from the words. Once the task completes, the file leaves `inbox/` and the WhatsApp room in web chat shows the transcript, in italics, where the placeholder and the attachment were. A note that could not be transcribed keeps both.

The spoken words are never read as a keyword, a command or a confirmation answer. Saying "stop" does not opt you out and saying "yes" does not approve a waiting question; type those. A voice note does count as a new message, so it cancels a question that was waiting on you, as any other message would.

Ogg (what WhatsApp records), MP3, AAC, M4A, WAV, FLAC and WebM are read, again by the file's own bytes. AMR, which some older phones send for forwarded clips, is not, and gets the unsupported reply. The 16 MB limit is the same as for images, which is over an hour of WhatsApp speech. A download that fails gets "That voice message could not be fetched. Please send it again." If transcription fails, the model still gets the request and the file and can transcribe it itself. Voice notes in a group follow the same rule as group photographs (see [Groups](#groups)). Replies stay text.

## GIFs

On the Baileys adapter a GIF, Giphy's included, reaches the bot as a picture. WhatsApp sends a GIF as a short MP4 video; Istota takes up to four frames spread over it and puts them side by side in one image, in order, and that image is what lands in your `inbox/` and what the model sees, with a line saying it is a GIF. The video itself is not kept. A caption is read like a photo's. Ordinary videos are still refused.

Decoding needs PyAV, which comes with the `whisper` extra; without it a GIF gets the unsupported reply, and `istota doctor` says so under `whatsapp.gif_decoder`. A GIF larger than 4K per frame, longer than two minutes or 3,000 frames, or that takes more than 20 seconds to decode is refused the same way. The Cloud adapter does not mark GIFs, so there a GIF is still an unsupported video.

## Receiving a picture

Ask for a chart, a screenshot or a meme, and on Baileys the picture arrives as a WhatsApp photo with the rest of the reply as its caption. The model saves the image in your workspace and embeds it in its reply the way it does in web chat, so the same answer shows the picture in the WhatsApp room in web chat too. A reply longer than WhatsApp's 1,024-character caption limit arrives as the photo followed by the text. It is still one logical send: one ledger row, one attempt, never retried.

What leaves is a copy. Istota reads the file from your own workspace only, re-encodes it without its metadata, so a photograph's location and camera details stay behind, and scales it down to 2,048 pixels on its long edge. PNG, JPEG, GIF and WebP are sent, one picture per reply, up to 16 MB before re-encoding. Any other picture in the reply, and one that cannot be read or sent, arrives as its alt text.

Pictures go only with a task's own answer to you, or to a group in answer to a member's message, and with a self-send's `--file` (below). A confirmation question, an alert, and a reply to a guest in a group stay text. The Cloud adapter does not send pictures yet: there, the picture arrives as its alt text.

## Groups

On the Baileys adapter, a WhatsApp group the bot's number belongs to becomes a [shared room](../reference/shared-rooms.md). It works like a Talk group: every message is recorded, the bot always answers when addressed, by default a small model decides whether any other message is meant for it ([when the bot speaks](../reference/shared-rooms.md#when-a-message-is-answered)), and the group appears in its members' web sidebar, where they can read the whole conversation and keep their own [notes](../reference/shared-rooms.md#my-notes) about it. The room has no composer in web chat: a message sent from there would reach nobody in the group, so you write in the group itself. The Cloud adapter still refuses group messages.

- **Joining.** Add the bot's number to a group from a phone whose number is bound to an Istota user. That user becomes the room's host. A group with no Istota user in it is not registered, and its messages are ignored. The bot never creates a group and never adds anyone.
- **Who is who.** A member's number bound to an Istota user is a member of the room; every other number in the group is a guest. Someone who joins later is a member once they write, if their number is bound to an Istota user. Nobody can be added to the room from web chat.
- **Addressing the bot.** Mention it, reply to one of its messages, or start with its name. By default nothing else is answered.
- **Guests.** A guest's message is answered as the host's emissary, and by default (`held`) the reply goes to the host's [private chat](../reference/shared-rooms.md#private-replies) with the bot for approval before it is posted to the group. Change it with `!room guests direct` or `off`.
- **Commands.** A member's `!command` in a group is answered in their own WhatsApp chat with the bot, and acts on the group's room. Anything the bot has for you alone about the group arrives in that chat too, headed "re: <group>", when you have messaged the bot's number before. Quote it to have the bot answer with the group's recent conversation in view, or to post into the group after you approve the text ([private replies](../reference/shared-rooms.md#private-replies)).
- **Quoted answers.** The bot quotes the message it answers when the chat has moved on since it, in a group or in your own chat. On Baileys the quote needs the original message, which the bot's sidecar keeps in memory for its last 256 incoming messages; after a sidecar restart, an answer to an older message goes out unquoted.
- **Photos and voice notes.** A member's photo or voice note reaches the bot when the bot would answer the message: one addressed to it (a caption that names or mentions the bot, or a reply to one of its messages), a captioned one the classifier decides is meant for it, or any message in a group where only one member is present. A file with no caption gives the classifier nothing to judge, so it needs addressing, except in a room set to the friendly disposition, where the classifier is asked about the file itself. A photo or GIF with no caption that the bot will answer waits 30 seconds first: if the same member sends a text in that time, the text is read as the file's caption and the two get one answer. The wait is `group_bare_file_hold_seconds` under `[whatsapp]`; `0` answers the file at once. The file goes to that member's inbox, as in a private chat. A photo nobody addressed to the bot is not downloaded into anyone's workspace, and a guest's file never is, since a guest's message is answered as the host and the file would land in the host's workspace. Either way the message is recorded in the room with a line saying what was sent, and the caption with it. A member's unopened photo, GIF or voice note can still reach the bot later: quote it in a message addressed to the bot, or send your own photo and then address the bot within two minutes, before it has answered anything else in the group. The file goes to the inbox of the member asking, which can be someone other than the sender when they quote another member's photo, and the line in the room changes to say it was opened. A quote reaches back a day at most, and only to messages the sidecar still holds in memory (its last 256, emptied on a restart). A guest's file is never opened this way either. A message the bot cannot open (a video that is not a GIF, a sticker, a document) is recorded the same way, caption included, so it shows in the room and in later answers' context. The bot does not answer it, and the group gets no "not supported" reply.
- **Leaving.** If the host leaves the group, the bot leaves too, and the room is archived. Removing the bot's number from the group [switches it off](../how-to/chat/switch-istota-off-in-a-room.md) for that group, and it stays off after it is added again until a member sends `!<name> on`.
- **Privacy.** The room's id is a hash of the group's id, not the id itself, since older group ids contain the creator's phone number.

Scheduled jobs and other conversations cannot post into a group; only the group's own turns, and posts its members approve, are sent there. Group traffic adds somewhat to the account-ban risk described above, so keep the bot to groups that want it.

No automated tier reaches a real WhatsApp account, so group support has been tested against recorded message shapes only.

## Operations

```bash
istota whatsapp pair                    # Baileys: link the number by QR scan
istota whatsapp pair --reset            # Baileys: same, after moving an unusable session aside
istota whatsapp restore-session         # Baileys: put an archived session back (daemon stopped)
istota whatsapp restore-session --list  # Baileys: list the archives, change nothing
istota doctor --only whatsapp.          # local readiness, the session, the billing state
istota whatsapp billing-status          # Cloud: read the circuit breaker without changing it
istota whatsapp billing-unblock         # Cloud: clear it, after checking Meta billing
```

`whatsapp.common` reports which fields are missing or invalid for the active adapter, never their values. `whatsapp.billing` reports the Cloud circuit breaker, the service attempts used against the cap, and the template attempts, which nothing local bounds; it skips itself under Baileys. `whatsapp.baileys_session` reports the paired session's permissions and ownership — and those of every session a re-pair has moved aside, since each archive is a full-account credential too and nothing deletes one. It does not repair any of them: if it says a file is readable by other accounts, fix it and run it again. `whatsapp.pairing_relay` asks the same question about the file a pairing code crosses processes in; on a deployment that is not pairing there is no such file, and that is what it says. `whatsapp.baileys_bridge` reports the link to the sidecar, names an open pairing window, says when no sidecar has come back to receive one, and fails when the paired session has not been open for 15 minutes; it only answers inside the process holding the bridge, so read it from the admin Health pane or the boot log rather than from a shell. `whatsapp.media_staging` reports the permissions and ownership of the directory an inbound photograph is staged in, and how many staged files have been left standing in it — one that has been there ten minutes is a photograph somebody sent that nobody answered. It is the one check here that answers under both adapters, since both stage, and it repairs nothing either: the repair available on that directory is deletion.

**Messages that arrive while the scheduler is restarting are kept.** On Baileys the sidecar is its own process and stays connected to WhatsApp while the scheduler restarts. A message, delivery status or group roster change that arrives while no scheduler is connected is held in the sidecar's memory and passed on, in arrival order, once the scheduler is back. The hold keeps at most 100 messages for at most four minutes; anything past either limit is dropped and logged as `reached nobody` in `sidecar.log`. Restarting the sidecar itself still loses what it was holding, because nothing about a message's content is written to disk. A message the scheduler had received but not yet processed when it stopped is also lost.

**Messages held during an outage get one reply per chat.** When Istota has been unreachable for a while, WhatsApp delivers everything it held in one burst once the connection is back. A message that reaches Istota more than ten minutes after it was sent is answered together with the rest of that backlog rather than on its own: Istota waits 30 seconds for the burst to finish, then sends one reply covering all of it, told how long ago each message was sent. A message sent after the connection is back joins that reply instead of being answered ahead of it. In a group only the messages the bot would have answered count, and a guest's messages are answered apart from a member's. A late YES, NO or `!confirm` is not applied to a waiting question, since the question may have been asked after the answer was typed; Istota says the answer arrived late and asks for it again. STOP and other commands still take effect. The threshold is `catch_up_after_seconds` under `[whatsapp]`, and `0` answers each message on its own.

The Cloud circuit breaker is persistent and deployment-wide. In `free_guard`, the first authenticated delivery status carrying `billable = true` trips it and every later send is refused. The message that revealed the charge may already have been billed; what the breaker buys is that the next one is not. Check Meta billing first, then `billing-unblock`. Switching to `allow_paid` also clears it.

Before relying on the surface, send one real message in each direction and confirm the delivery states reach what you expect. The automated tests drive a fake at each adapter's boundary; they cannot prove token validity, template approval, number quality, what Meta bills, or that a paired session survives a WhatsApp protocol change.

## Deployment

Put the `[whatsapp]` block in `config.toml` and restart the stack. Under Baileys, add `whatsapp-baileys` to `COMPOSE_PROFILES` to start the Node sidecar; under the Cloud adapter no profile is needed, because the web service serves Meta's callback at `/webhooks/whatsapp` when WhatsApp is on. A profile cannot read the config, so turn the sidecar's on only when `provider = "baileys"`.

An inbound photograph is staged under the state directory, 0700, and deleted as soon as it has been copied into the sender's own folder, so the steady state is an empty directory; `istota doctor` reports anything left standing in it under `whatsapp.media_staging`. There is no setting for that location: both the sidecar and the daemon derive it from `db_path`.

**Pairing works from the stack, the first time included.** With the profile on and no session yet, the sidecar starts, creates the session directory and offers codes. Pair through Admin, Connections with the typed-phrase control, or with `istota whatsapp pair --reset`: the flow asks the running sidecar to stop rather than starting one of its own, so it needs nothing the containers do not already have. A plain `istota whatsapp pair`, or any request without the phrase, is refused as a live session, since from the daemon's side a session that was never paired looks like a working one. The own-sidecar mode of `istota whatsapp pair`, with no daemon running, needs a checkout with Node and does not arise on the stack.

A user's WhatsApp number is bound with `istota user ensure --whatsapp-number`. Read the warning under "Identity and enrollment" before managing that from an inventory: version control would then carry a value with authority.

## Reverse proxy (Cloud only)

Baileys receives over a local socket and needs nothing in front of it. The Cloud adapter's callback needs two things the application cannot enforce for itself. The stack's nginx does both; a hand-rolled front end has to.

The verify token arrives as a **query value** on the GET handshake, and nginx's default log format writes the whole request line. Turn the access log off for `/webhooks/whatsapp`, or use a format that logs `$uri` rather than `$request`. Istota logs the handshake itself under a stable event name and without the token.

That is only half of it, and the other half is not in the proxy. Uvicorn's own access log renders the path with its query string, so the receiver would write the token to the container log or the journal whatever the front end does. Both shipped shapes run the receiver with `--no-access-log`, and the combined `istota serve` process has always disabled it. A receiver you start yourself needs the same flag.

The POST body limit has to sit above Istota's own 256 KiB cap so the application answers an oversized body with its own 413 rather than nginx answering with an HTML page Meta will retry against. The shipped configurations use `client_max_body_size 512k` on that one path. The raw body must reach the application unmodified: `X-Hub-Signature-256` is computed over the exact bytes, so anything that rewrites, re-encodes or buffers-and-reserializes the body breaks every request.

## Switching adapters

Change `provider`, provision the new adapter, and restart. What survives is everything that is not one adapter's: user bindings and their bootstrap numbers, opt-outs, conversation tokens, task history, and the ledger rows already written. What does not survive is the learned identity of the adapter you left and the state derived from it. On the first message after the switch, Istota latches the new adapter's identity onto the binding from the bootstrap number and raises one alert per user saying it did, because re-establishing a principal from a phone number alone is worth telling somebody about.

Going **to Baileys**, Meta's 24-hour window state is discarded — a Baileys message opens no conversation Meta knows about, and keeping the timestamp would authorize a free-form Cloud send later on. Switch back and the window fills in again from the first Cloud message.

Going **away from Cloud**, Meta's callback stops being served the moment the new configuration is loaded: both handlers answer 404 and the deployment provisions no receiver. **Meta's outstanding traffic is lost.** Messages still in its retry queue reach nothing, and an outstanding `sent_whatsapp` row keeps whatever state it had, because the delivery status that would have settled it cannot arrive either. Unlike SMS, there is no complete-but-inactive shape that keeps a switched-away adapter's callbacks authenticating. If that matters, let the surface go quiet before you flip it.

## Switching off

Set `enabled = false`. The routes refuse every request and the sidecar is not provisioned. Outstanding rows keep their last state. User bindings, opt-outs, ledger rows and conversation history all survive, so turning it back on resumes where it stopped. A paired Baileys session is left on disk: nothing deletes it, since a switch back re-uses it, and a credential deleted on your behalf is the wrong default. Remove it by hand if you are done with the number, and unlink the device from the phone. Two things sit beside it and are part of the same clean-up: every `whatsapp-baileys-session.<timestamp>` archive a re-pair left, each a full-account credential of its own, and `whatsapp-pairing.json` if a pairing window was open when the surface was switched off.
