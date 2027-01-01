---
name: google_workspace
triggers: [google drive, google docs, google sheets, google calendar, google chat, google workspace, gmail, spreadsheet, gws]
description: Google Workspace operations via gws CLI (Drive, Gmail, Docs, Sheets, Calendar, Chat)
cli: true
env: [{"var":"GOOGLE_WORKSPACE_CLI_TOKEN","from":"setup_env","sensitive":true}]
egress: external
---
# Google Workspace skill

Interact with Google Workspace services using the `gws` CLI, accessed through the skill wrapper.

## Authentication

Credentials are injected automatically via the skill proxy. Do not hardcode tokens or attempt to read credential files.

Two different failures look alike, and telling them apart is the difference between useful advice and wrong advice:

- **No token at all**: the user has never connected their Google account, or disconnected it. Send them a connect link (below) rather than naming a settings page.
- **Insufficient scope**: they are connected, but did not grant this service, or granted it read-only and the command writes. Google says so explicitly: `insufficientPermissions`, `ACCESS_TOKEN_SCOPE_INSUFFICIENT`, or a 403 mentioning scope. Tell them which service and level the command needs, and that Settings → Google Workspace shows what they granted and lets them change it. A change requires reconnecting: Google has to ask them again.

Read-only is the conservative default on most instances, so **assume nothing about write access**. The write verbs below (`sheets +append`, `drive +upload`, `calendar +insert`, `docs documents create`, `chat +send`) all need the read-and-write level for their service. An instance can also decline to offer a service at all, in which case no amount of reconnecting will help and the operator has to enable the API.

### Connecting from chat

When the user asks to connect Google, or a command fails because they have no token, run:

```bash
istota-skill google_workspace connect-link
```

It sends the user a one-use link in their private chat. You never see the link. Opening it shows which Google services will be connected, and "Continue to Google" takes them to Google's consent screen. The link works once and expires after 15 minutes unless the operator set another time. The reply looks like `{"status": "ok", "services": ["Drive (read-only)", "Gmail (read and write)"], "connected": false, "expires_at": "...", "delivered_to": "whatsapp"}`. Tell the user the link is on its way, name the services, and say where it went. `connected: true` means a Google account is already connected; a new link reconnects it, which is how a changed service selection takes effect.

Refusals come back as `{"status": "error", "reason": ...}`:

- `no_scopes`: no services are selected. Send the user `settings_url` from the reply and tell them to pick services there first.
- `not_configured`: Google Workspace is not set up on this server. Only the operator can fix that.
- `not_owner_turn`, `scheduled_turn`, `incognito`: a link is only sent in answer to the user's own message, outside scheduled runs and incognito rooms. Tell them to ask themselves, in a normal chat.
- `no_private_room`, `no_external_origin`, `too_many_links`: say what it means in plain words. Never ask for a password or a code in chat instead.
- `link_already_sent`: this request already sent a link, and a task sends one. If `connected` is true, Google is connected now; carry on with the request. Otherwise tell the user the link is in their private chat, and that if it expired or did not work they ask again in a new message.

## Commands

All commands go through the skill wrapper. A command names a service, a resource and a method as separate words. Ids, filters and every other parameter of a method go into `--params` as one JSON object, and the request body goes into `--json`. There is no flag for a single parameter, so `--fileId`, `--query` and the like are refused. Only the helpers, whose names begin with `+`, have flags of their own.

```bash
istota-skill google_workspace drive files list --params '{"q": "name contains '\''report'\''"}'
istota-skill google_workspace drive files get --params '{"fileId": "FILE_ID"}'
istota-skill google_workspace drive +upload /path/to/file.pdf --parent FOLDER_ID

# Sheets
istota-skill google_workspace sheets spreadsheets create --json '{"properties": {"title": "Budget"}}'
istota-skill google_workspace sheets +read --spreadsheet SHEET_ID --range "Sheet1!A1:D10"
istota-skill google_workspace sheets +append --spreadsheet SHEET_ID --json-values '[["a","b","c"]]'  # the first sheet
istota-skill google_workspace sheets spreadsheets values append --params '{"spreadsheetId": "SHEET_ID", "range": "Sheet2", "valueInputOption": "USER_ENTERED"}' --json '{"values": [["a","b","c"]]}'

# Docs
istota-skill google_workspace docs documents get --params '{"documentId": "DOC_ID"}'
istota-skill google_workspace docs documents create --json '{"title": "Notes"}'

# Calendar
istota-skill google_workspace calendar +agenda
istota-skill google_workspace calendar +insert --calendar primary --summary "Meeting" --start "2025-01-15T10:00:00+01:00" --end "2025-01-15T11:00:00+01:00"
istota-skill google_workspace calendar events list --params '{"calendarId": "primary", "timeMin": "2025-01-15T00:00:00Z", "timeMax": "2025-01-16T00:00:00Z"}'

# Gmail (labels and drafts; reading and sending are the email skill's, below)
istota-skill google_workspace gmail users labels list --params '{"userId": "me"}'
istota-skill google_workspace gmail users messages modify --params '{"userId": "me", "id": "MESSAGE_ID"}' --json '{"addLabelIds": ["STARRED"]}'

# Chat
istota-skill google_workspace chat spaces list
istota-skill google_workspace chat +send --space spaces/SPACE_ID --text "Hello"
istota-skill google_workspace chat spaces messages create --params '{"parent": "spaces/SPACE_ID"}' --json '{"text": "Hello"}'
```

### Host paths

Any argument naming a file **on this machine** (`drive +upload /path/to/file.pdf` is the one the commands above use) must be inside the user's own workspace, their channel directory, the task's deferred directory, or the copy of an attachment you were sent. Anything else is refused before the command runs, with `"reason": "host_path_refused"`. Copy the file into the workspace first if it is somewhere else.

**Under `gmail` the rule is narrower, the same as `email --attach`:** a file you upload through the raw API (`--upload` on `drafts create`) must be inside the user's own workspace or your task's own temp directory. Not the conversation's folder and not the copy of an attachment you were sent: those hold material other people put there, and mail takes it out of the task. Copy the file into the workspace and attach the copy.

Model Armor is not available through this skill: the `modelarmor` service and the `--sanitize` flag are refused before the command runs, with `"reason": "gws_argument_refused"`.

### Reading and sending Gmail go through the email skill

This skill does not send mail. `gmail +send`, `+reply`, `+reply-all`, `+forward`, `users messages send` and `users drafts send` are refused before the command runs, with `"reason": "gws_argument_refused"`, and the message names the email verb to use. Send, reply and forward with the email skill's Gmail account instead, so the mail goes through the same approval check as any other mail:

```bash
istota-skill email send --account gmail --to user@example.com --subject "Hello" --body "Message body"
istota-skill email reply MESSAGE_ID --account gmail --body "Thanks"
istota-skill email forward MESSAGE_ID --account gmail --to user@example.com
```

It does not read mail either. `+triage`, `+read`, `+watch`, `users messages list` and `get`, `users messages attachments get`, `users threads list` and `get`, `users drafts get` and `workflow +email-to-task` are refused with the same reason. The email skill does all of it:

```bash
istota-skill email list --account gmail --unread                       # the inbox, or --folder LABEL
istota-skill email search "from:anna@example.com newer_than:7d" --account gmail  # Gmail query, all mail
istota-skill email read MESSAGE_ID --account gmail                     # adds thread_id and labels
istota-skill email read MESSAGE_ID --account gmail --headers           # every header, and Gmail's sender check; --raw for the source
istota-skill email thread MESSAGE_ID --account gmail
istota-skill email attachments MESSAGE_ID --account gmail --dest {workspace}/attachments
```

Labels, `messages modify`, moving to the trash and drafts (`create`, `update`, `delete`, `list`) stay here, with the message ids the email skill prints. A draft's own `message.id` from `users drafts list` can be read with `email read`. A draft you create waits in the user's Gmail until they send it themselves.

Gmail push notifications are not available either: `gmail users watch` and `users stop` are refused with the same reason. List what changed with `gmail users history list` instead.

Google's own identifiers are untouched: file, folder and spreadsheet ids and a filter in `--params` that contains a slash are not host paths and are passed through as written.

Relative input paths resolve against the user's workspace, so `+upload notes.pdf` means the file of that name in it. Files are copied into private read-only storage before `gws` opens them. Directory arguments and local output files are unsupported; use stdout for output. Run through `istota-skill`, which cleans up the copies after the command ends.

`drive +upload` sends the file to Google, and the check it goes through is the read rule rather than the mail rule, so an attachment you were sent or a channel file can be uploaded to Drive where it could not be mailed. Telling an upload from a read means knowing every gws verb, which is a list that would go stale against a program shipped elsewhere, so only `gmail` is narrowed, as a whole service. Chat's attachment upload keeps the read rule too.

### Helper commands (prefixed with +)

| Service | Command | Description |
|---|---|---|
| Sheets | `+read` | Read a range |
| Sheets | `+append` | Append rows |
| Calendar | `+agenda` | Show upcoming events |
| Calendar | `+insert` | Create an event |
| Drive | `+upload` | Upload a file |
| Chat | `+send` | Send a text message to a space |

`istota-skill google_workspace <service> <command> --help` lists the flags of a helper. The parameters of a method are in its schema, below.

## Working with output

All commands return JSON. Parse with Python:

```bash
istota-skill google_workspace drive files list --params '{"q": "name contains '\''budget'\''"}' | python3 -c "
import sys, json
data = json.load(sys.stdin)
for f in data.get('files', []):
    print(f'{f[\"id\"]}  {f[\"name\"]}')
"
```

## Pagination

For large result sets, use `--page-all` to auto-paginate (streams NDJSON):

```bash
istota-skill google_workspace drive files list --page-all --params '{"q": "mimeType='\''application/pdf'\''"}' | head -100
```

Limit output to avoid overwhelming context. Use `| head -c 50000` as a safety measure for unbounded queries.

## Dry run

Preview the API request without executing:

```bash
istota-skill google_workspace drive files list --params '{"pageSize": 10}' --dry-run
```

## Error handling

Check exit code. On failure, stderr contains error details:

```bash
if ! result=$(istota-skill google_workspace drive files list --params '{"pageSize": 10}' 2>/tmp/gws_err); then
    cat /tmp/gws_err
fi
```

## Schema introspection

The parameters and the body of any API method, for `--params` and `--json`:

```bash
istota-skill google_workspace schema drive.files.list
```
