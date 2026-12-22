# Google Workspace

Access Google Drive, Gmail, Calendar, Sheets, Docs, and Chat through the [Google Workspace CLI](https://github.com/googleworkspace/cli) (`gws`). The bot runs `gws` through the skill wrapper, `istota-skill google_workspace`, which returns structured JSON. [Contacts](contacts.md) uses the same Google connection through its own skill and the People API, and so does the [email skill's Gmail account](../reference/messaging/email.md#connected-accounts), which is how the bot sends Gmail.

The operator configures one OAuth client ID and secret for the instance. Each user then connects their own Google account and chooses which services Istota may access. Configuring the client does not grant access to any account or to an entire Workspace organization. Personal Google accounts can connect too, if the OAuth app's audience allows them.

Istota ships without Google client credentials. Create a client in a Google Cloud project you control: it owns the consent screen, enabled APIs and registered callback URL. An API key cannot replace the OAuth client ID and secret for this connection. Do not distribute a shared client secret with an image or source checkout; Google's [OAuth credential policy](https://developers.google.com/identity/protocols/oauth2/policies#handle-client-credentials-securely) requires keeping it private.

## Setup

### 1. Create Google Cloud OAuth credentials

1. Go to [Google Cloud Console](https://console.cloud.google.com/apis/credentials)
2. Create a project (or select an existing one)
3. Enable the APIs you need. Only an enabled API can be offered to users, so this list bounds the `scopes` ceiling below:
    - Google Drive API
    - Gmail API
    - Google Calendar API
    - Google Sheets API
    - People API (for Contacts)
    - Google Docs API
    - Google Chat API (only if you intend to offer the skill's `chat` verbs)
4. Configure **Google Auth platform → Branding** with an app name, support email and contact email. Under **Audience**, choose Internal for an app restricted to your Google Workspace organization, or External for personal accounts or users outside it. Internal is available only to projects associated with an organization. For an External app in Testing, add every account that will connect under **Test users**. See Google's [consent setup guide](https://developers.google.com/workspace/guides/configure-oauth-consent).
5. Under **Data Access**, add the scopes you intend to allow in Istota. Use the [scope table below](#scopes-reference); enabling an API and declaring its OAuth scopes are separate steps.
6. Open **Google Auth platform → Clients → Create client** and choose **Web application**. This is the server-side OAuth client, not a Desktop app client or a service account.
7. Add an **Authorized redirect URI**:
   ```
   https://your-hostname/istota/google/callback
   ```
8. Copy the **Client ID** and **Client Secret** into the instance settings described below. Keep the secret private.

:::note
Istota constructs this URL from `[site] hostname`, with `/istota/google/callback` as the path. Register the exact URL, including scheme, port if present, path and absence of a trailing slash. Production hosts use HTTPS; literal localhost/loopback development hosts use HTTP. The Nextcloud sign-in callback (`/istota/callback`) is a different OAuth flow. See Google's [redirect URI rules](https://developers.google.com/identity/protocols/oauth2/web-server#redirect-uri-validation).
:::

For an External app left in Testing, refresh tokens for Workspace scopes expire after seven days, so users must reconnect. For ongoing use, move the app to In production and complete any verification Google requires for your audience and scopes. Publishing and verification are separate steps; personal-use and internal apps can qualify for verification exceptions. A Workspace administrator may also need to allow the app. See Google's [token expiry rules](https://developers.google.com/identity/protocols/oauth2#expiration) and [verification requirements](https://developers.google.com/identity/protocols/oauth2/production-readiness/sensitive-scope-verification).

### 2. Configure Istota

On the stack, open **Admin → Connections → Google Workspace** and choose **Configure**. This opens the existing Configuration editor filtered to Google Workspace (`/istota/admin/config?section=google_workspace`). You can clear the filter to see other settings.

1. Set `google_workspace.enabled` to `true` and `google_workspace.client_id` to the ID from Google.
2. Set the deployment credential `istota_google_workspace_client_secret` to the matching secret. Use the credential field, rather than putting the secret in the raw TOML editor.
3. Set `google_workspace.scopes` if you want a different service ceiling from the defaults below.
4. Review and submit the change, complete the editor's confirmation, and wait for the stack to restart.

The [web config editor](../how-to/operate/change-configuration-from-the-web.md) applies the settings and secret together. It is read-only without the host applier, or when the relevant resource is managed by an external plan. Environment overrides also remain read-only. The card reflects loaded configuration after the restart; unsaved edits do not change its status. Use the same Configure action for later edits and secret rotation. **Settings → Connections** is where each user authorizes their own Google account.

The admin card reports **Disabled**, **Setup incomplete** or **Configured**, with the client ID, whether the secret is set, the callback URL and each service's maximum access level. It lists additional scopes separately because they have no per-user service picker control. “No services are allowed” appears only when all service rows say No access and there are no additional scopes. Configured means the required settings are present; it does not verify credentials, enabled APIs or Google consent settings and makes no Google request.

If the card reports a missing site hostname, set `[site] hostname` in `config.toml` ([changing a setting](../how-to/operate/manage-the-stack.md#change-a-setting)), then restart the services. The hostname is read-only in Configuration. Use the card's callback URL when registering the redirect URI in Google Cloud.

For file-based configuration, set these values in `config.toml`:

```toml
[google_workspace]
enabled = true
client_id = "123456789-abc.apps.googleusercontent.com"
```

On the stack, the secret goes in `/srv/app/istota/secrets/istota_google_workspace_client_secret` on the VM. The container exposes it as `ISTOTA_GOOGLE_WORKSPACE_CLIENT_SECRET`. Follow the [deployment credential procedure](../how-to/operate/manage-the-stack.md#replace-a-credential) to replace it and restart the services. Outside the stack, set that environment variable for both the web process and daemon; it overrides `[google_workspace] client_secret`. The client ID stays in TOML. Restart both processes after changes. Keep the existing `ISTOTA_SECRET_KEY`: it encrypts users' stored OAuth tokens and is unrelated to the Google client secret.

The default scopes offer read-only access to Drive, Gmail, Calendar, Sheets, Docs and Contacts (including Other contacts).

**`scopes` is a ceiling, not a request.** Each user picks their own subset of it on the settings page, and the connect redirect asks Google only for what that user chose — so listing a service here costs nothing for the users who leave it switched off. It has to be a hard maximum rather than a suggestion: the OAuth client belongs to a Google Cloud project whose enabled APIs you control, and a scope for an API the project has not enabled fails at Google's end with an error the user can do nothing about. Enable the API first, then list its scope.

Narrowing `scopes` also narrows grants users already made. Every token Istota hands to a task is limited to the granted scopes the current ceiling still covers: when a stored grant holds more, Istota asks Google for an access token without the rest, so the services still offered keep working without a reconnect. The admin Connections page lists the users whose grant is wider than the ceiling. If Google will not issue the narrower token, Istota stops using the grant and asks the user to reconnect. A grant with nothing left inside the ceiling gets no token at all.

```toml
[google_workspace]
enabled = true
client_id = "..."
scopes = [
    # Offering the full variant adds a "Read and write" option to that
    # service's picker; it does not force write access on anyone.
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/calendar.readonly",
]
```

Changing this list never rewrites an existing grant — nothing revalidates one at startup. A user keeps whatever they consented to until they reconnect, and the settings card shows where the two differ.

For Contacts on an existing install, enable the People API in the Google Cloud project. If `scopes` is explicit, add `https://www.googleapis.com/auth/contacts.readonly` and `https://www.googleapis.com/auth/contacts.other.readonly`; use `https://www.googleapis.com/auth/contacts` instead of `contacts.readonly` to offer read and write. Users must select Contacts and reconnect to grant the new access. Other contacts remains read-only at both levels.

### 3. Install the gws CLI

The istota image ships `gws` on `PATH`, so a server needs no step here. For an install outside the image, download the matching release binary from the [googleworkspace/cli releases page](https://github.com/googleworkspace/cli/releases) and place it on your `PATH`.

### 4. Connect a user's Google account

Each user connects their own Google account from **Settings → Connections → Google Workspace**:

1. User logs in to the Istota web interface and opens `/istota/settings/connections`
2. The **Google Workspace** card lists one row per service with an access level: no access, read-only, or read and write. Services outside the instance ceiling are fixed at "No access" and say so
3. User picks their levels and saves, then clicks **Connect**
4. Google's consent screen asks for exactly the scopes that selection resolves to. The user may still deselect individual boxes there
5. After granting access they land back in the app, and each service's row reports what Google actually granted beside the level being asked for

OAuth tokens are stored per-user in the database and auto-refreshed on each task execution. Users can disconnect at any time from the same card.

### Connecting from chat

A user who talks to Istota only on WhatsApp, SMS or Talk can connect without signing in to the web interface. When they ask to connect Google, or a Google command fails because they have no token, the agent runs `istota-skill google_workspace connect-link`. Istota sends a one-use link to the user's private chat. It is the same kind of link as a [secret link](../reference/credentials.md#secret-links), and it follows the same rules: it is only sent in answer to the user's own message, never from a scheduled run, a correspondent's mail or an incognito room, and it expires after `[secret_links] ttl_seconds` (15 minutes by default). One message from the user gets at most one link, however many times the agent asks for one. The agent never sees the link. When the link was not the first thing the agent did on that message, which is the usual case when a Google command failed first, the message and the page add "This link was requested partway through other work. Only continue if you want to connect your own Google account."

The link opens a page naming the account, the Google services that will be connected and their levels, and the expiry. Opening it changes nothing, so a chat app's link preview cannot use it. **Continue to Google** spends the link and goes to Google's consent screen, which asks for the services the user selected on the card above, or the instance ceiling if they never chose. After consent the token is stored for the link's user and the browser lands on a page saying Google is connected. A notice in the user's chat confirms it, so a forwarded link that someone else used shows up at once. Whoever completes the consent screen attaches their own Google account to the link's user; they cannot reach anyone else's.

If no services are selected, the agent gets `no_scopes` and sends the settings address instead. A failed or cancelled consent ends on the same page with a one-line reason, and the user asks for a new link to try again.

### What the card shows

The card reads the granted scopes back out of the stored token, so it reports what the user consented to rather than what was asked for. Each service's row carries the whole account of that service — the level to ask for next time, what Google currently holds, and whether that grant is partial — rather than splitting it across a picker and a separate grant list; the connection state itself is a status pill beside the card title, as on every other service card. Five states are worth knowing:

- **"Reconnect needed"** with "Google refused the stored connection" — Google answered `invalid_grant` when Istota tried to renew the access token: the user revoked access, or the seven-day limit of an app in Testing ran out. The same happens when Google will not issue a token limited to a narrowed ceiling. The stored grant is kept and still shown, Istota stops asking Google until the user reconnects, and the user gets one notification in the bell saying so. Network errors and Google outages change nothing.
- **Partial** on a granted service — the consent screen's boxes were not all ticked.
- **"Your grant is narrower than what this instance now asks for"** — the selection or the ceiling changed after the grant was made. Some commands will fail until the user reconnects. This is the state behind most "the bot can't see my calendar" reports.
- **"This instance no longer allows some of the access you granted"** — the operator narrowed the ceiling after the grant was made. Tasks get a token without the scopes that were removed; reconnecting drops them from the grant itself. When none of the grant is still allowed, the card says so and tasks get no token at all.
- **"Also granted, not recognised as a service"** — a scope in the token that Istota's service map does not know, usually a hand-edited `scopes` list. It is displayed verbatim rather than hidden.

Changing the selection requires reconnecting: Google has to ask again. The connect flow already sets `access_type=offline` and `prompt=consent`, so a reconnect issues a fresh refresh token.

:::note
The consent screen appears on every connect, not only the first. Istota requests offline access and forces consent on reconnect so it can obtain a refresh token again. Offline access alone can omit a refresh token when the user has already authorized the client. Without one, the new access token would expire without a way to renew it.
:::

### Troubleshooting setup

| Symptom | What to check |
|---|---|
| Google Workspace card is missing | Enable `google_workspace.enabled` in the instance configuration and apply the restart. |
| “Google Workspace not configured” | Set the client ID and enable the integration, then restart the web process. |
| `redirect_uri_mismatch` | Compare Google's registered URI with the URL built from `site.hostname`, including `/istota/google/callback`. |
| `invalid_client` or a failed code exchange | Check that the client ID and secret belong to the same Web application client and that both services loaded the new secret. |
| Access blocked or user not allowed | Check the app's audience, test-user list, verification status and Workspace administrator's app policy. |
| Reconnect needed after seven days | Check whether the External OAuth app is still in Testing. The card and a bell notification tell the user when Google refuses the token. |
| An API is disabled or permissions are missing | Enable the service's API in the same Cloud project, check the instance scope ceiling, then have the user select access and reconnect. |

Replacing the OAuth client ID requires users to reconnect: existing refresh tokens belong to the old client. Rotating a secret for the same client is different; update the instance credential and restart both services before retiring the old secret.

## Usage

Once connected, the model loads the `google_workspace` skill from the on-demand menu when a request needs it (e.g., "upload this to google drive", "create a spreadsheet", "check my google calendar").

The bot invokes `istota-skill google_workspace <args>` (the skill wrapper); the OAuth token is injected proxy-side rather than exposed to the model.

### Example interactions

- "Upload the Q1 report to my Google Drive"
- "Create a spreadsheet with these expenses"
- "What's on my Google Calendar this week?"
- "Read the data from my Budget spreadsheet"

### Gmail

A user who connected Gmail also has a Gmail account in the [email skill](../reference/messaging/email.md#connected-accounts), with no second step. The bot sends, replies to and forwards Gmail there, through the same [outbound approval gate](../reference/messaging/email.md#which-outgoing-mail-waits) as every other mail: "Send an email from my Gmail to user@example.com" is held as a draft when the policy says so, and approving the draft sends it from Gmail.

`gws` does not send Gmail. `gmail +send`, `+reply`, `+reply-all`, `+forward`, `users messages send` and `users drafts send` are refused before `gws` runs (`gws_argument_refused`), and the refusal names the email command to use instead. Mail sent through `gws` never met the approval gate, which is why the path was removed rather than kept beside the new one. Reading Gmail, labels and creating a draft the user sends from Gmail themselves still work through `gws`.

`gmail users watch` and `users stop` are refused before `gws` runs too, with the same reason, but the refusal names no email command, since none does this. Watch sends the mailbox's address and a change id on every change to a Pub/Sub topic the caller names, which can be one in somebody else's Google Cloud project.

Sending from Gmail needs Gmail at read and write, which is `gmail.modify` in `scopes`. The default ceiling holds `gmail.readonly` only, so the operator has to add it, as before.

A scheduled job can answer mail that arrives in Gmail: its precheck runs `email watch --account gmail` and its prompt runs only when there is something new (see [watching a connected account](../reference/messaging/email.md#watching-an-account)). Such a job usually runs as a correspondent, without the Google Workspace skill, and its Gmail token is asked of Google for Gmail alone.

## Settings

`[google_workspace]` in `config.toml` holds `enabled`, `client_id` and `scopes` (the ceiling each user's own selection is bounded by). The client secret is `ISTOTA_GOOGLE_WORKSPACE_CLIENT_SECRET`; on a server it is the secret file `istota_google_workspace_client_secret`.

## Security

- OAuth tokens are stored in the database, scoped per-user
- The access token is routed through the credential proxy (`GOOGLE_WORKSPACE_CLI_TOKEN` is stripped from the subprocess env and injected server-side)
- Each call runs `gws` with a fresh, private config directory created outside the sandbox and removed after the call, so Google's API descriptions are fetched per call rather than cached where a task could plant one that sends the token elsewhere
- `--sanitize` and the `modelarmor` service are refused (`gws_argument_refused`): Model Armor builds its host from an unvalidated location, which could send the token to another server
- Every Gmail send verb is refused (`gws_argument_refused`), so all Gmail goes out through the email skill and its approval gate. So are `users watch` and `users stop`, which would send the mailbox's change notices to a topic the caller names. Gmail settings verbs that could forward mail need scopes Istota never requests
- Network isolation allowlists specific Google API hosts (googleapis.com subdomains) when the user's Google credentials are present (authorized via the credential set, decoupled from prompt-time skill selection)
- Users can only access their own Google account data
- The skill sends data to Google, so a scheduled job with limited network access needs a `skill:google_workspace` approval on its Network access card before it can use it (see [egress](../reference/sandbox.md#what-each-task-may-reach)). The same approval is needed before such a job can reach Gmail through the email skill
- A job answering connected-account mail as a correspondent never loads this skill, and the Gmail token it gets is refreshed with the Gmail scope alone, so it cannot reach Drive or the rest of the connection, and is not stored, so the user's own token keeps its scopes. If Google will not narrow the token, the job is refused (`gmail_narrowing_refused`) rather than given the wider one
- Disconnect removes all stored tokens immediately
- The per-user scope selection is clamped to the instance ceiling server-side, at connect time — a client asking for more than the operator offers gets the operator's level, not its own
- The scopes stored from a consent are clamped to the ceiling too, since the scope list travels through the browser on its way to Google; the access token from that consent is never handed out when it carries more, and the first use refreshes it down
- Every refresh asks Google for the stored grant's scopes that the ceiling still covers, so narrowing the ceiling takes effect at the next refresh rather than at each user's next reconnect
- The token is what Google enforces. The scope selection narrows what a user hands over; it is not a second authorization layer, and the network allowlist is not keyed on it

## Scopes reference

One row per service, matching `src/istota/credentials/google_scopes.py` — the single table the picker, the granted-scope display and this document all read.

| Service | Read-only | Read and write |
|---|---|---|
| Drive | `.../auth/drive.readonly` | `.../auth/drive` |
| Gmail | `.../auth/gmail.readonly` | `.../auth/gmail.modify` |
| Calendar | `.../auth/calendar.readonly` | `.../auth/calendar` |
| Sheets | `.../auth/spreadsheets.readonly` | `.../auth/spreadsheets` |
| Docs | `.../auth/documents.readonly` | `.../auth/documents` |
| Contacts | `.../auth/contacts.readonly` + `.../auth/contacts.other.readonly` | `.../auth/contacts` + `.../auth/contacts.other.readonly` |
| Chat | `.../auth/chat.spaces.readonly` + `.../auth/chat.messages.readonly` | `.../auth/chat.spaces` + `.../auth/chat.messages` |

Prefix every scope with `https://www.googleapis.com`. Gmail's write level is `gmail.modify` rather than the bare `gmail` scope: it covers reading, sending and labelling without granting permanent deletion.

Chat needs both a spaces scope and a messages scope at each level, and appears in no default configuration — the skill documents `chat spaces` verbs that need it added to `scopes` (and the Chat API enabled in the Cloud project) before they work.

A scope outside this table still works if you put it in `scopes`. It gets no picker row, so no user can decline it — which is exactly why it is **requested unconditionally**, on top of whatever they did choose, and named on the card as something the instance always asks for. That is what keeps narrow scopes (`drive.file`, `gmail.send`, `calendar.events`) working, and it is why an entirely unmapped `scopes` list still connects. A grant carrying an unmapped scope is displayed verbatim under "not recognised as a service".
