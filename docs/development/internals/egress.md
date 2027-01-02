---
sidebar_label: Network access
---

# Network access

This page covers the egress decision for someone changing it: where it is made, what a grant hangs on, what enforces it, what is left open on purpose, and what verifies it. Why the rule is as it is: [About network access](../../explanation/network-access.md). What each kind of task may reach: [The task sandbox](../../reference/sandbox.md#network-access). What an owner does is in [How to give a job network access](../../how-to/automate/give-a-job-network-access.md), and what an admin does in [How to review network requests](../../how-to/operate/review-network-requests.md). Those pages carry no source paths, so a change to the code below has to be carried to them by hand.

## The finding behind it

A task that can read private data and also fetch an arbitrary URL can be made to leak that data in the URL. The security audit named this H-2, and the general case cannot be closed while a task has both open browsing and private data.

**H-2 is closed for an unattended task on its job's own terms. It is not closed for an attended turn.** `tests/test_egress_closure.py::TestTheDefaultRecords` shows the canary reaching the attacker's host on both brains, so the accepted risk stays a tested statement. `TestHoldStopsACanary` beside it shows that `[security.outbound] url_checks = "hold"` stops that address, for an attended turn and for a job with full access. See [Holding an address](#holding-an-address).

## Where the code is

| What | Code |
|---|---|
| The decision for a task | `rooms/scopes.py`, `reach_for_task` |
| Grants, refusals, digests, the operator's side | `rooms/egress.py` |
| The proxy's list for a task | `executor.py`, with the proxy in `sandbox/network_proxy.py` |
| WebFetch | `session/tools/web_fetch.py`, and `brain/_web_fetch_mcp.py` for the CLI |
| The verb rules of limited tasks, and the refusal log | `lib/egress_log.py` |
| The approval link | `rooms/job_approval_links.py` |
| Requests for a user's own chats, and an admin's decision | `rooms/network_requests.py`, `rooms/network_decisions.py` |
| Allowed and blocked sites | `rooms/site_rules.py` reads, `rooms/network_decisions.py` writes |
| Asking from a chat | `skills/network_access/` |
| The record of what was sent, and the question before each send | `outbound/` |
| Connections of the broker | `credentials/broker/intercept.py` |
| The pages' routes | `webui/egress_routes.py`, `webui/job_routes.py`, `webui/assignment_routes.py`, `webui/network_request_routes.py` |

## The decision

`rooms.scopes.reach_for_task` computes one answer per task, from the root of the `parent_task_id` walk, so a subtask or `!retry` copy gets its root's answer. `Reach.egress_hosts` is None for any public host, or the exact set of hosts approved. The tasks that get each are listed in [The task sandbox](../../reference/sandbox.md#what-each-task-may-reach).

TASKS.md counts as unattended because a limited task can write a line into it, so a line cannot be reviewed as a job's text can. A line that needs the web fails with an ordinary refusal in its result. A personal briefing's model has no tools, since the daemon gathers its sources before the model starts ([Briefings internals](briefings.md)).

## Grants and subjects

A row in `egress_grants` means approved, and there is no pending or denied state. A grant hangs on a subject: `cron:<job name>`, `assignment:<id>`, or `chat` for a [user's own chats](#a-users-own-chats), which alone is an admin's to grant. A personal briefing and a TASKS.md line have no subject, so nothing can be granted to them and their refusals are not recorded. Settings, Scheduled jobs and Settings, Assignments are where an owner decides; the routes for it stay under `/settings/network`, with no listing of their own, since each page reads a subject from its own listing.

`db._migrate_egress_retire_subjects` deletes the rows the earlier `briefing:<name>` and `tasks-file` subjects held and closes their open bell rows.

| Entry | Meaning |
| --- | --- |
| `<host>` | That exact host at 443, for WebFetch and the shell. A Full job keeps it on the shell; a public job's shell does not get it. No subdomain, scheme, path, wildcard or IP literal. `<host>:443` is the same entry |
| `<host>:<port>` | That exact endpoint, for the shell only, if the operator allows it (below). An IP literal goes here, with IPv6 in brackets |
| `skill:<name>` | One `external` skill. `skill:browse` runs on the isolated profile with no credential verbs |
| `public:<digest>` | This exact job text runs with no private data and open web |
| `open:<digest>` | This exact job text runs as it did before, with the user's browser profile and every skill |
| `mail:<digest>` | This exact job text, while limited, sends mail under the user's own Sending mail setting rather than holding all of it (`send_mail = "policy"`) |

The digest covers a job's `prompt`, `command`, `skill`, `skill_args`, `publish_shared_kv`, `publish_shared_kv_trusted`, `send_mail`, `precheck` and `mail_posture`. The publish pair is there because a job's answer goes where they say, into other users' briefings. `send_mail` is what a `mail:` approval is of, the `precheck` runs in the job's sandbox and decides what its prompt reads, and turning `mail_posture` off widens what a stranger's mail can reach. The last three came after approvals existed, so at their defaults they add nothing to the digest and an approval granted before them still matches; set, each adds its name as well as its value. The sync resolves `prompt_file` into `prompt`, so the file's content is covered. Editing any of them drops the job's `open:`, `public:` and `mail:` approvals and asks again, unless the setting below covers the job. A schedule, model or delivery edit does not.

The re-ask explains itself. When the job's row names the digest a dropped grant named, the sync keeps that text and the grant's time on the `egress_refused` row (`approved_text`, `approved_at`), and each later edit moves only `text_changed_at`, so the diff on the job's page always runs from the text the grant named, and a harmless edit cannot hide a later one. A grant the upgrade seeded says it was carried over rather than approved (`approved_via`), since nobody read that text. A grant naming other text records nothing, and that request reads as a plain ask. The diff splits on `\n` alone, so text whose digest moved cannot read as no change, and it spells out what a browser would not draw (`\u{200b}`), because a model reads a zero-width or tag character and the owner would not see it. The Access control's dialog shows the full text with the same characters spelled out, and says so above it (`describe_subject` returns each text field through `egress.visible_text`, and `hidden_characters`), since that dialog is where an owner approves text they may not have written (#982).

The undrawn set is the categories `Cc`, `Cf`, `Cn`, `Co`, `Cs`, `Zl` and `Zp` (tab excepted, line breaks kept) plus the Default_Ignorable code points they miss, the variation selectors among them. Nothing is refused at parse: a flag emoji and a joined emoji are built from these characters, so a job may hold them and the owner sees them spelled out. Lookalike letters show as ordinary changed lines.

Past 100,000 characters or 2,000 lines the page says it is too long to compare and offers only the Access control, whose dialog shows the whole text. The page's one-click approval is `POST /settings/network/access` with the digest from the same read as the diff, so a later edit gets `stale_job`. Approving, dismissing or removing the job ends the record. The bell's text stays fixed; the explanation is on the page it links to, since the text is model-writable and a push can reach a shared room.

An endpoint grant can reach a private address or a port other than 443, so it needs both sides. The owner's grant says which job, and the operator has to allow the endpoint already, in one of three ways: `[security.network] extra_hosts`, which names that exact endpoint and also opens it to every task; an `egress` grant in `[private_hosts]`, which covers any port on that host and opens nothing until a job is granted it; or, for an admin's own jobs, a credential the admin added and bound to that endpoint. A credential a task made with `istota-credential new` does not count, because the model chose its URL. Nor does an accepted share's, whose URL the sender chose, or a non-admin's, because any user can add one. No other consumer's grant in `[private_hosts]` counts. `egress.operator_endpoints` is that rule.

`add_grant` refuses an endpoint the operator does not allow, and `executor._egress_grants_in_force` checks again for each task, so withdrawing the operator's side withdraws what was granted on it. A plain name in that table or in `extra_hosts` may resolve to a private address too. A credential binding lets only a literal address be private: a bound name must still resolve public, because listing a name switches off the proxy's address check and its DNS would then decide where the daemon connects.

An entry cannot state a loopback, link-local, multicast, unspecified or reserved address, because the proxy connects from the daemon's network. A name the operator wrote is checked by nothing further, as it always has been. A binding adds nothing by itself: the grant is what puts an endpoint on the list. CRON.md's `egress` drops and reports an endpoint the deployment does not allow, so a `once` job does not wait on a button that refuses.

Only an authenticated person writes a grant: the web route for the signed-in user's own subjects, an admin's decision on a request for a user's chats, the one-use approval link, the operator's `istota egress`, and the one-time seed. `tests/test_egress_grants.py` holds that list, and no skill CLI or deferred handler imports a writer. An approval carries the digest of the text the person was shown, on the page or by `istota egress list`, and a row that has moved since is refused; the CLI refuses an `open`, `public` or `mail` grant with no digest. An approval also binds the task: an occurrence whose `prompt`, `command`, `skill` or `skill_args` differ from its job row runs limited, so a task queued before an edit does not run on the edited row's approval. A precheck's task is compared on the row's `precheck`. A limited job's `mail:` approval is bound the same way, so a queued occurrence of edited text holds its mail.

## A user's own chats

An attended root names the subject `chat` (`egress.CHAT_SUBJECT`), whose grants are hosts an admin approved for that user's own turns. Egress stays open for such a task. The grant widens the shell's list only, through `Reach.granted_hosts`, as a Full job's does, and `Reach.egress_subject` stays unset, so an attended turn records no refusals. `reach_for_task` reads the grants only when nothing is withheld, so a subtask in a shared room gets none, and a guest's, a correspondent's or an SMS turn has returned before the question is asked. `tests/test_chat_network_reach.py` is the table of who gets them.

`_valid_subject` and `subject_exists` answer False for `chat`. That is what keeps a user from approving a host for themselves: `/settings/network/grants`, `/grants/remove` and `istota egress grant` all go through them. The one writer is `approve_chat_host`, called by `network_decisions.approve`, which only the admin routes reach. `istota egress list` prints the hosts on its `chat` line, and the rules of `site_rules` that apply to the user as `site HOST allowed|blocked for everyone|USER` (`sites` with `--json`). It gives no way to change them.

`rooms/network_requests.py` files a request and names no writer of grants, so a skill CLI may import it; `rooms/network_decisions.py` decides, and an import of it from a skill or a deferred handler fails `tests/test_egress_grants.py`. A request is a row in `network_requests` with states of its own, since `egress_refused` records what a task ran into and has no author, reason or decision. Grant, request and notifications change in one transaction.

- **A refused connection files nothing.** The person's yes to the exact host is what makes a request. In Settings the signed-in person typed it. From a chat, `network_requests.confirmed_host` needs a confirmed park whose declared action, on the task's gate entry where the sandbox cannot write, holds the host as a whole ASCII word within the part a phone prompt shows. The skill also refuses a turn that is not the user's own, a scheduled one, and one in an incognito room.
- **The host and the reason are a model's words** on a request from a chat, so no log line, push or stored notification carries either. The admin page spells out undrawn characters in the reason and says who wrote it. For the same reason the notification has only a link to that page.
- **No step-up proof.** The Configuration page asks one for `extra_hosts`, which opens a host to every task and may name the local network. This opens one public host to one user, and one click undoes it.
- **Revoking does not stop a running task**, since the proxy's list is built once for each task. Stopping the task does.

## Allowed and blocked sites

`site_rules` has an admin's allow for everyone, and a block for everyone or for one user. What each does is in [the reference](../../reference/sandbox.md#allowed-and-blocked-sites).

**One user's allow is not in the table.** It is a chat grant with a `network_requests` row, `created_via = 'admin'`, so that the user sees and can remove it. `GET /admin/network` joins both stores in `sites`, and `POST /admin/network/sites/remove` picks the store from the row it is given.

**The writers** are `allow_site`, `block_site` and `remove_site_rule` in `rooms/network_decisions.py`. The admin routes are their only callers, and `tests/test_egress_grants.py` holds that. An allow for everyone approves each pending request for that exact host, so each of those users gets a grant of their own, which outlives the rule. A block denies the pending requests it covers and deletes no grant. `own_hosts` can be neither allowed nor blocked, and the host of `[nextcloud] url` cannot be blocked. No log line has the host.

**`site_rules.blocking` is the boundary.** A browser, a resolver and a proxy client read more spellings of one host than one: capitals, a final dot, IDN, percent encoding, short and numeric IPv4, IPv4 inside IPv6. Both sides are brought into one form and folded further than any of them does, which can only cover more. So it must never decide an allow: that is a plain comparison of exact names. `SiteRules.blocks` is also true, where there is any block, for a host that is neither a name nor an address.

**Read once for each attempt**, by `executor.task_site_rules`, and a required argument of `build_task_runtime`. If the read fails, the attempt fails.

| Where a block holds | How |
|---|---|
| Programs, and the broker behind them | `NetworkProxy._refuse_blocked`, before the allowlist, and with no checkpoint too, as in a heartbeat check. It is not written to the refusal log, since the owner of a limited job could not answer it |
| WebFetch, the browser, skill commands | `Checkpoint.ask`, for `client.BLOCKABLE_PATHS`. The comparison stands outside the `try` whose failure is a yes, and one that fails is a block |
| A sender that gets no answer | `strict`: see [below](#the-record-of-traffic) |
| The page where the browser ended up | `admission._ask_landed`, before the text and links are handed over. A page with text or a picture and no address is refused too. A screenshot names its page in `X-Browse-Page-Site`, which an older browser image does not send |
| A cron `skill:` job | `scheduler._run_skill_task` makes a `Checkpoint(record=False)` where there is a block. It answers from the blocks, has no policy and leaves no row. A plugin gets none, and the jobs that run in the daemon (Garmin) have a fixed provider |
| What a limited job's owner is asked | `executor.file_egress_refusals` leaves out a blocked host |

The `claude` CLI's own proxy gets no rules, since it carries only the model endpoint.

**An allow has two effects.** `scopes._open_grant_hosts` adds the allows for everyone to `Reach.granted_hosts`, where a chat turn or a Full job with nothing withheld has them. And `Checkpoint.allowed`, the plain names among the grants in force of an unlimited task, takes an address of them out of every check but `private_hidden` (`_checks_that_count`). That is in the checkpoint and not in the policy, so that `record` counts what `hold` would stop. It holds for each chat and job approval, whoever gave it and when. An address that was not read whole, an address on another port and typed text keep all their checks. `rules.evaluate` takes the same names as known.

An allow for everyone does not count as named by the user (`egress.user_named_endpoints`).

## Asking ahead

A job's `egress` in CRON.md lists hosts and `skill:` entries. The sync stores it in `scheduled_jobs.egress_request` and files each entry with no grant and no row in `egress_refused`, which is the one list the owner answers and the bell reads. So a declaration is the same kind of thing as a refusal: it grants nothing, and the file is model-writable. It is outside the digest, because it widens nothing. A skill the owner could not approve is dropped at parse, along with `open:` and `public:`, and no log line names an entry.

Each `egress_refused` row records who filed it first in `origin` (#1336): `declared` for the CRON.md sync, `runtime` for a seam that refused the job while it ran. The first writer wins, so a host a page made the job ask for stays `runtime` after the file names it too, while its row lasts, and a declared host the run then hit stays `declared`. Eviction drops declared rows before runtime ones, since the sync files those again from the file. Declared means only that the file names the entry: a task a page steers can write a name into CRON.md too, which is why Approve all lists every name before it approves. `egress.request_origin` reads it, and a row counts as declared only while the file still asks for it; a row from before the column reads from the file alone.

`open`, `public` and `mail` are approved through a dialog that shows the whole text, so for them the file alone decides. The job's page lists the two apart, and Approve all and Deny all (`POST /settings/network/declared`, `egress.decide_declared`) cover the declared set alone: the page sends the set it showed, anything else is `409 requests_changed`, every entry is decided in one transaction, and a raised reach in the set is approved only with the digest of the text the dialog showed. A runtime refusal is never covered, for the reason the bell has no Allow. `istota-skill schedules access` tells a task, per job in the file, what still waits on the owner under the deployment's default, and only counts the runtime refusals, since a page chose those names.

A declared row also records which CRON.md text filed it (#1336). The sync writes `cron_loader.content_digest` of the text it parsed into `egress_refused.file_digest` when it first files the row, and again when an edit asks again (`reopen`), since that is a new filing from new text. A task with `files` in reach, either a web task in its owner's private room or a Talk or WhatsApp task in a room `private_replies.draft_review_destination` accepts (`executor._records_cron_md_digest`), reads CRON.md's digest before the brain runs and again when it ends, and writes the second into `tasks.cron_md_digest` only if the two differ and the change was the task's own: no other task of the user ran meanwhile (`db.other_task_overlapped`, running now or finished since the start), and none of Istota's own CRON.md writers stamped a write since the start. Those writers are `storage.write_user_config_file` (the scheduler, the job page, `istota apply`) and the Files page's editor, which stamp `_config_writes` in `shared_kv` to the millisecond (`db.note_config_write`); a task's file tools do not go through either.

A failed read or a missing file records nothing. One writer stays unrecorded: the owner editing the file in Nextcloud or on disk while the task runs. `egress.declared_requests_by_task` joins the two on read, so it does not matter which side writes first. The latest web task holding the digest gets the requests, only while its room is still the owner's private room and `open_declared` is not empty, and the web chat shows a card under that task's reply.

The card has the job page's Approve, Deny, Approve all and Deny all and posts to the same routes, so it adds no way to grant. If anything else edited the file between the task and the sync, the digests differ and there is no card; the bell and the job's page still show the request. Nothing checks whether the task read untrusted content, because nothing records that and any heuristic misses a channel (the shell, a skill reading mail, a workspace file). What guards Approve all is the confirmation, one component in chat and on the job's page, which lists every name and shows the job's text when the set raises the reach.

A Talk or WhatsApp task gets a one-use link instead of a card (`rooms/job_approval_links.py`; `declared_requests_by_task(surfaces=("talk", "whatsapp"))`). The link is a `job_approval` secret link bound to `egress.job_approval_digest`, the open declared set and the job's text, and its signed-out page shows every name and the whole text before Approve all, always, since the reader may never have seen it. Approving goes through the same `decide_declared`, with `decided_via="link"`, only while the set and text are the ones the link was issued for and the page showed. A decision made anywhere else spends the link. There is no answer by reply: a classifier reading free text must not be the thing that grants network access.

A `once` job with an unmet declaration, or a `reach` the setting does not cover, holds its fire in `check_scheduled_jobs`. The hold comes ahead of the staleness check and such a job is exempt from that check, since an approval can take days and a fire skipped as stale would spend its only slot. A manual run is refused while the job waits, in `run_scheduled_job_now`, which is the path behind `istota job run`, `!retry`, the bell and the job's Run now in Settings.

That refusal also covers a disabled or suspended `once` job, which the page does not show as waiting because nothing is firing it: a successful run would still delete it. The hold is read from the grants and not from the rows, so a dismissal does not release the job and the page keeps naming what it waits for.

A `once` job that declared nothing still fires limited and takes its refusal rows with it when it deletes itself. An occurrence deletes its job only if it ran the text the row and the file still hold: the completion path compares `tasks` with the row, and `cron_loader.remove_finished_once_job` compares the file under its lock, since an edit may not have reached the row. An edit kept this way goes through the sync's edit path, so its approval is dropped and the job holds again, and the sync clears `last_run_at` so that a dated job is not left a year from its next slot.

## Stored credentials

An assignment, and a job without a room, hold a stored credential only by an approval of their own (#1391). It uses the tables above: a request is a `credential:<name>` row in `egress_refused`, an approval is `credential:<name>` in `egress_grants` for an assignment and `credential:<digest>:<name>` for a job, since a credential in a job is as strong as the text that uses it. The digest rule, the re-ask with its diff and the lifecycle in CRON.md are those of `open` and `mail`. Host grants stay separate: approving a credential does not open its site.

`broker.grants.needs_approval` says which tasks this is: a wake and every task that descends from one, room or no room, and a task without a room that descends from a job. `ensure_credential_grants` writes an approved name to the task's snapshot with revision 0 (`APPROVAL_REVISION`; `put_grant` counts from 1), and `check_credential_use` asks for the approval again at each use, so taking it back stops a running task. `egress.credential_subject` answers only for the wake or the occurrence itself, so a subtask and a `!retry` copy get none.

- **One writer.** `approve_credential`, called by `POST /settings/network/credential` alone. `add_grant`, `decide_declared`, the one-use link and the CLI refuse the kind, and `open_declared` leaves it out, so neither the chat card nor the link shows one.
- **The request says nothing back.** `vault_access_request` answers the same for a name that exists and one that does not. A refused `get`, entry or one-time code files the same request by itself; a placeholder the proxy refused does not. Both write the refusal log under the credential's name, so a field such as `portal_username` is filed as `portal`. The answer repeats the name asked for, and the limit counts those.
- **Which jobs can hold one.** `egress.credential_bar` names why a job cannot: it has a room, is public, answers other people's mail, or runs a skill command. The sync ends the approvals of a job that comes under one.
- **When the name goes.** Deleting a credential, or moving a field to another entry, calls `egress.forget_credential`, so a new credential under the name starts without approvals.
- **Reading a value.** A read on the public socket needs the reveal mark and then the task's access, which for these tasks is the approval. They are refused for the missing approval first, since that refusal files the request.

With the broker off none of this is checked: the pages show no Credentials card, the sync files no request and clears the open ones, and a `once` job waits on none. Forge tokens and share secrets cannot be approved here.

## The deployment default

A job's `reach` says what it runs as: `limited`, `public` or `full`. `private` is the earlier spelling of `limited`, and a job that states nothing is limited. `[security] scheduled_job_max_unapproved` is the widest a job gets with no approval, `public` by default. A typo reads as `limited`, and the config editor asks for a typed confirmation. `egress.unapproved_reach` holds [the table](../../reference/files/cron-md.md#network-access).

The job page's Access control is one route, `POST /settings/network/access`, over `egress.set_job_access` and `cron_loader.update_job_reach_in_cron_md`. The file is written with no database transaction open. A wider choice writes it first and refuses if it cannot, and a crash or a moved text after that leaves a `reach` with no approval, which grants nothing the file could not already ask for. Limited takes the approvals off first and leaves a file alone unless what it says would run as more or keep asking, so an unwritable file cannot hold a job on full access. The writer refuses a document with an entry it could not read, since the rewrite is built from the jobs that parsed and would delete the rest. A choice the setting covers stores no approval, so editing its text raises nothing to answer.

Asking for less is never worse off. A job stating nothing stays limited under `public` so that one needing memory does not run without it and give a worse answer with no error. It runs on `full` under `full` because that is what the operator asked for.

The answer is on the occurrence. `_create_scheduled_job_task` writes `tasks.egress_unapproved`, so a config change moves nothing already queued, and it covers no other source type. An approval still counts under every setting, so a job with `open:` approved and `reach = "public"` runs on Full access, as the page says. An occurrence the setting let run publishes its answer untrusted, whatever `publish_shared_kv_trusted` says: nobody read the flag, and a page can write the answer. Removing an approval leaves a dismissed request, so a job whose file still asks does not ask again.

`public` is the default because a page a public job reads has nothing private to steal. What remains is the job's own text, which no person reads under this setting. `full` reopens H-2 for scheduled jobs: each occurrence runs as an approved `open:` does, with the user's browser profile, every skill, no verb rules and unheld mail, so instructions a job reads can send what it holds to any public host. `istota doctor` warns under `security.egress_open_jobs` while it is `full`.

## What enforces it

The effect on each way out is in [the reference](../../reference/sandbox.md#what-each-task-may-reach). Behind it:

- WebFetch on both brains uses `WebFetchPolicy.exact_hosts`, checked on every redirect hop before anything resolves. On the CLI the policy is in the document that `istota_web` reads.
- `WebFetchPolicy.own_hosts` and the browser proxy's `BROWSER_OWN_HOSTS` refuse the install's own names (`webui.origin.own_hosts`) before any grant is read, and `_egress_grants_in_force` drops a grant that names one. `extra_hosts` is the operator's and is left alone.
- A Full job adds its own host and endpoint grants to the shell's list through `Reach.granted_hosts`, under the same operator check. With nothing withheld, the sites an admin allowed for everyone are in it too. A public job and a job answering a stranger's mail add none, since they read input strangers wrote with open WebFetch.
- `developer` stays in a limited task. Without `skill:devbox` it has no exec socket, so a shimmed `npm` or `node` exits 120.
- `briefings` source and block writes are refused because the daemon fetches what they name, and the `briefings_config` ones because research runs with open web on what they write.
- Mail in a limited task is held, a reply the job defers with `email output` included, unless the job's text holds an approved `mail:` (`send_mail = "policy"`, `ISTOTA_SEND_MAIL_POLICY` beside the limit). Mail naming the bot's address is refused either way. A task whose reach cannot be read is treated as limited here. Gmail through the email skill needs `skill:google_workspace`.
- `room post` from a limited task has no private origin, so it is refused.

A heartbeat `shell-command` has no task row and no subject. It reaches operator hosts only.

A skill plugin is always `external`. A plugin whose manifest says `egress: local` does not load, and doctor's `skills.plugins` names it.

## Refusals and the bell

Each seam appends `{"channel", "entry"}` to `egress-refused.jsonl` in the task's control directory, and the executor reads it when the task ends. A refused task is told where it can be answered, by `lib/egress_log.refusal_advice`: the page of its subject's kind, or that nothing can be approved for a task with no subject. A refused hostname can carry data, so it stays in the framework database, only its owner reads it, no log line names it, and it is never pushed. The channel decides what a line may become, so `https://open/` cannot read as a request for full access.

The CONNECT proxy's 403 names its reason in `X-Istota-Refused`, as the credential broker's refusals do: `blocked_by_admin` for a blocked site, `host_not_allowed` for a target off the task's list, `address_not_public` for a listed name whose answer is a private address, `plain_http_not_brokered` for plain http to a listed host no credential is bound to. The words are fixed and the refused name is never in the reply, so a task can tell a missing grant from a network fault.

The bell has one row per subject with fixed text. Its detail names the subject and no host, and its one action opens the job's or the assignment's own page, through a redirect whose path carries only the row's integer. There is no Allow in the bell, because a hostile page chooses the hostname.

A verb refusal logs nothing, since no grant could allow a verb.

## Public jobs

A public job is the research posture applied to one job, approved or allowed by the setting. It keeps its user identity, its room and its delivery target. It has `browse`, `skills`, `untrusted_input`, `writing` and `sensitive_actions`, and loses everything else. `sensitive_actions` is there because a public job can still ask for approval and wait for it in its room; research has no room and does without it.

- It has no memory, no files, no vault and no conversation context, and its prompt names none of the user's email addresses. Its prompt keeps the user id and the user's timezone.
- It has no notes of its own in its room. `Channels/<token>` is not bound and `CHANNEL.md` is not loaded, because in a private room that file is the user's notes.
- Its deferred files are purged except `subtasks`, because the directory is writable by a model reading strangers' pages. A declared approval ask is read before that purge, and can only make the job wait.
- A subtask of a public job is public too, and so is a `!retry` copy.
- The posture is on the task row. `tasks.egress_posture` is written once by the daemon before the model runs, as `public` or `private`, and the drain and descendants read that rather than the job row, which a `once` job has lost by then and an edit can change in flight. An occurrence nobody decided whose job has gone drops its deferred files, and its descendants withhold every scope. A job re-run is a new occurrence and decides from the job as it stands.
- It needs the sandbox, the network proxy, the skill proxy and the browser. A missing one fails the job with the same reason research gives, so a job's last error can read `briefing_research_network_unavailable`.

## Jobs that answer connected-account mail

A job whose precheck is `email watch` on a connected account reads mail strangers wrote. Its prechecks run as the job's own limited task. Its prompt, in the correspondent posture (`mail_posture`, [`CRON.md`](../../reference/files/cron-md.md#mail)), keeps the job's egress decision unchanged and narrows what it holds instead: the withheld set is everything but the bot mailbox's correspondent allowance, plus `google_workspace` and the room's notes, and the email skill is bound to the message the precheck found. `Reach.mail_trigger` carries that message, `ISTOTA_MAIL_TRIGGER` puts it in the skill proxy's base env, and both the CLI and the `mail_account` and `gmail_token` channels refuse anything else with `posture_refused`. With `google_workspace` withheld, whether the job may read Gmail comes from a separate marker, `ISTOTA_MAIL_TRIGGER_GMAIL` (open egress or a `skill:google_workspace` grant), and the token it gets is narrowed to Gmail and never stored. Its mail follows the same `mail:` rule as any limited job. A job's own sends never write a thread grant. The user's own words are the only source of `own_send`, and a job has none.

## The record of traffic

Every sender asks one checkpoint before anything leaves and tells it afterwards how much went. By default it allows everything and records. What an admin sees of it is in [the reference](../../reference/sandbox.md#the-record-of-traffic).

The senders keep their own transport, since a proxy for all of it would see a host and a number of bytes and neither the URL, the recipient nor the typed text.

| Module in `outbound/` | Holds |
|---|---|
| `client.py` | The sender's side: `Outgoing`, `Verdict`, `Client`. Standard library only, since `istota_web` and every skill command import it |
| `checkpoint.py` | The daemon's side, one `Checkpoint` for a task attempt, with its socket. `for_finished_task` is the one for mail that leaves after the attempt, and `may_share` asks through it about what a person released |
| `recipients.py` | Who receives a share: how each kind is spelled, and `ask`, which a command calls before it gives somebody something. Standard library and `client.py` only |
| `origin.py` | Who named a destination, and whether a URL was given or composed. `given_to` is the rule for a share |
| `public_words.py` | Whether a text asks for something public, by the beginnings of words in the languages of `[i18n] languages` |
| `url_checks.py` | The checks on URLs and typed text, as pure functions. They decide nothing |
| `url_policy.py` | What becomes of an address that fails one, where addresses are held, and the question to the small model |
| `holds.py` | The question to the user: who can be asked, its text, what a yes lets through, and its removal |
| `rules.py` | The rules that turn rows into findings |
| `store.py` | Three tables, for rows, findings and reviews: write, close, open a problem again, prune |
| `evidence.py` | The transcripts that findings keep: copy, size limits, delete |
| `transcript.py` | Reading one of them, in both formats, and what another admin may see of it |
| `trial.py` | Other limits for the rules, run over the stored rows and compared with the findings. `istota traffic try-limits` prints it |
| `review.py` | The scheduled review by a model: what it reads, its figures, and what counts of its answer |
| `report.py` | What the admin page reads, grouped in SQL |
| `paths.py` | The paths, what each can count, and what is not covered. The page is drawn from it |
| `lookups.py` | The audit hook that asks for skill commands |

**Rules for a sender.** Run your own checks first; if they refuse, call `done(refused=True)` and do not ask. Call `ask` before anything leaves, the name lookup included. If the verdict is not allowed, do not send, and answer with your usual kind of refusal and the reason `client.code(verdict)`: `outbound_blocked` for a blocked site, otherwise `outbound_refused`, or `outbound_held` where the user is asked. Then call `done` with the byte counts you have, and leave out what you cannot count. `ask` has counted a composed URL and typed text already.

Where each path asks:

- **Programs.** `NetworkProxy`, after the blocks and its own list and before it resolves the name. Bytes are counted before each send and reported at `stop()`, which ends the upstream connections, the broker's too. So nothing waits for a client.
- **Broker.** `intercept._requests`, once for each request. A brokered CONNECT is asked about before its lookup, and that ask stands for its first request. A key in an authentication header that came from no placeholder and equals no value the user has for the site is `other_key`. The request is still sent, and the key leaves that function in no form.
- **WebFetch.** `_fetch`, at every hop, on both brains.
- **Browser.** `browser.admission.browser_request`, the one client of the container for tasks. The `browse` command also hands over the text of the page it read (`given_text`), so that a word from a page does not count as private.
- **Mail.** `mail.send.deliver`, directly before the backend, for every recipient. If one is refused, the mail goes to none.
- **Shares.** `outbound.recipients.ask`, once for each recipient and before anything is made. If one is refused, nothing is shared. Both byte columns stay NULL and there is no `done` afterwards, since no command can say how much somebody received. An attempt counts, also one that the server then refuses. The places:
    - Nextcloud: `nextcloud.shares.ask_recipient`, in front of both functions that POST a share, and `_post_into` and `cmd_talk_create` in the skill. Posts into a conversation are cleared, because their readers were checked.
    - A folder from another server: `skills/shares._open(write=True)`, about its owner. That the user accepted the folder clears nothing, since its owner is who would plant an instruction. The folder's name and the owner's display name are not passed on as names the user may have said, because the owner chooses them.
    - ntfy: `cmd_send`, for a topic that is not the user's own.
    - WordPress: `WordPressClient.request`, for every write but a DELETE, unless the verb passes `public=`. `run_ability` asks for each ability that the site does not mark as readonly, whatever its method, since the site's own notes choose that.
    - Google Workspace: `google_workspace/recipients.py` reads the recipients out of the arguments, directly before `gws` replaces the process.
    - What a person releases: `checkpoint.may_share`, in `private_replies.deliver_request`, `relays.deliver_question` and `webui/app.relic_share_answer`. Its caller holds no write transaction. It asks for a new delivery only, never for the recovery of a stale claim.
- **Skill commands.** `istota.skills` installs a Python audit hook that asks at each name lookup, once for each host and process. After a refusal, every error envelope of the command has the reason `outbound_refused`, or `outbound_blocked` where one of the hosts was blocked. A skill plugin gets no socket and is not covered.

**The socket** is in the daemon's temp directory and bound into no sandbox. A skill command gets its path as `ISTOTA_OUTBOUND_SOCKET`, which the package takes out of the environment before anything else runs.

**If there is no verdict.** With no socket, no answer in time or an unreadable one, `client.on_failure` decides, and the client logs `outbound_checkpoint_unavailable` once for each process. It allows, except for a judged address while addresses are held. That one is refused as `unchecked`, which is no row's `stopped` and opens no finding. A failure inside the checkpoint does the same and marks the path as incomplete for the task.

**Where a site is blocked, no answer is a no** on every path of `client.BLOCKABLE_PATHS`, since the site may be the blocked one. `Checkpoint.strict` says so, and a sender learns it beside `hold_seconds`: `BrainRequest.outbound_strict` and `WebFetchPolicy.outbound_strict` for WebFetch, `ISTOTA_OUTBOUND_STRICT` for a skill command. A process that has it and no socket makes a client all the same, which then refuses. Such an ask waits up to `VERDICT_SECONDS` (10). A failure inside the checkpoint stays a yes: it has compared the host by then.

The checkpoint keeps everything in memory and writes once, in `close()`, after the proxies have stopped. A daemon that is killed loses the rows of the attempts that were running. **No log line names a destination**, because a host name can carry data by itself.

**Telling the admins.** `store.add_hit` returns what it raised: a new finding, or one closed as real that it opened again. `Checkpoint._find` hands those to `notifications/resolvers/traffic_finding.tell` in the same transaction, which writes the rows and leaves the pushes to the daemon, since `for_finished_task` also runs in the web process. An open finding with a `closed_at` is a problem that happened again; a manual reopen clears the field. Whatever closes or deletes a finding has to call `traffic_finding.close`, because the badge counts rows without asking a resolver. A notification that fails costs the notification alone.

**The answer to a stranger.** On an account that answers strangers, the writer's address is outside text, so every answer hits `unasked_send`. `Checkpoint._but_the_answer` takes out that hit, for the path `mail` and the address that `stranger_limits.answered_writer` returns. It is not added to `known`, which holds bare destinations for every path and would clear a share as well. The address is `processed_emails.sender_email` of the mail the task answers, and the row must have `stranger_run` or `released_by`. The account's setting would not do: on a thread the account started, the poll lets an unproved sender through, and a forged From could then name a third person. An answer there is still a hit, whoever wrote, and so is one to a held mail that was approved. A trusted writer never gets this far, since `mail.send._cleared` counts them as named by the user. A `!retry` copy and a keeper's answer have no row, so the lookup follows `parent_task_id` from them to the original. A lookup that fails leaves the finding. The row in `task_traffic` does not change.

**Trying a limit.** The rules take their limits as a parameter, `rules.LIMITS` by default, so `trial.py` runs the real ones. It tries the rules in `TRIED_RULES` and names every other one in `rules.RULES`, `stopped_url` among them, or in a stored finding. A new rule goes into `RULES`, and a new path needs nothing but its entry in `UNASKED_LIMITS`.

**Keeping the transcript.** When a rule hit, `Checkpoint.close` calls `evidence.keep` after the transaction. By then the brain has returned, so its files are complete:

- **native:** the session logs of the attempt, byte for byte.
- **claude_code:** the CLI's JSONL files in the task's harness directory, opened through `sandbox.confined`. Only the lines of the conversation are copied, without image data. The CLI also writes lines about the account and its requests.

`for_finished_task` has no attempt of its own, so it takes the newest one that left any. Where something is left out, the copy has a line of the type `traffic_evidence`, with the `event` `cut` or `unreadable` and the number of bytes. Each copy is a row in `traffic_evidence` and a file in `traffic-evidence/<user>/` beside the database. `store.kept_tasks` decides how long both stay. `evidence.drop_unkept` runs in every clean-up, and the callers that do not wait for it are the route that closes a finding as expected, the deletion of an incognito room and the removal of a user.

**Reading the transcript.** `transcript.py` turns both formats into the same entries: model text, thinking, calls, results, summaries and notes. It starts at the first model turn, because what stands before it is the assembled prompt, with the user's memories and earlier messages of the room. `GET /admin/traffic/findings/{id}/transcript` gives the task's own `prompt` in its place. It answers the same 404 unless the finding lists the task, the task is still there, `groups.rooms.task_readable_by` lets the admin in and a copy can be opened. The admin task page asks the same function.

`for_viewer` leaves out what belongs to the task's user alone when another admin reads: `!steer` notes, the text of a compaction summary, which can repeat the prompt, the arguments and result of a command that `agent.events.is_private_command` names, and all of the model's words where the task asked its user something. A transcript does not always say whether a command was private, because the session log cuts long arguments and a copy can have a gap. Such a call or result counts as private.

A private command that runs in the background answers through `BashOutput`, which with no id also lists the commands of all jobs. From the first start of one, or a gap that can hide one, every `BashOutput` and `KillShell` is private. The exception is a `job_id` that an earlier start gave to a command that is not private. A file with the rest of a long output is private when a private result named it.

**The review.** `review.run_due` is the body of the `traffic-review` gate, off by default (`[traffic] review`). It runs when the newest row of `traffic_reviews` is done and older than `review_every_days`, or failed and older than a day. While the primary brain is unavailable it waits. Its steps:

1. **Read**, in one snapshot. The period starts where the last finished review ended, 30 days back at most. It ends `task_timeout_minutes` ago: a task's rows are written when it ends, with the times of its contacts, so the rows of a task that still runs belong to the next period.
2. **Count.** Every figure comes from SQL before the model is asked. The figures name no user and no destination.
3. **Store the review as failed.** `start_review` refuses when another one was started since, so two processes make one call. A process that dies leaves a row that holds the next try back for a day.
4. **Ask** through `sleep_cycle._run_sleep_cycle_brain`, with no tools. The prompt has a JSON line for each user, path, destination and `named_by`, 1,000 at most, and up to 50 open or real findings with what the user asked for. Each value is on one line with undrawn characters spelled out, inside one kind of fence. `origin.asked_for` gives the user's own words. The review leaves them out where somebody else wrote the turn, for an incognito room, and where one of the admins could not open the task (`task_readable_by`), since a comment is for every admin.
5. **Apply** the answer in one transaction. The two ops are `comment` and `finding`; an entry of any other shape is dropped and counted. An id counts if it was shown and still means the same row or finding.

A new finding goes through `store.add_hit` with the rule `review`, one for each user, with numbers summed in SQL. The text goes into the review's comments. Lines that all have a live finding of a rule get a comment there and open nothing, and so nothing in an answer changes a finding of another rule. A destination that an admin marked as expected is not raised again, except `public` and `unnamed`.

**A path that has stopped** is found by code, also when the call fails: rows on 5 of the 14 days before the period, none in it, and at least half as many tasks as in the time before. It stays in `figures.stopped` until the path records again, and an `incomplete` mark is no record. `traffic_finding.tell_review` and `close_review` handle its notification, and the one for a failed review.

**On the page**, the figures and the model's words stand apart. `GET /admin/traffic` gives `reviews` with the figures and only the number of comments, and each finding its newest comment, which the page labels as the model's.

`tests/test_outbound_paths.py` finds every module that can open a connection and fails on one that is neither a path nor listed with a reason, so a new sender cannot go unnoticed. `TestTheSharingGuard` there does the same for shares: every use of a function that gives something to others, every module that holds a share or Talk address, every verb of the `nextcloud` and `shares` skills, every skill with commands, every WordPress verb that passes `public=`, and the pinned version of `gws`. When `GWS_VERSION` moves, read the new version's commands again before you move `CHECKED_WITH`. The guard does not see a new verb in any other skill, a skill plugin, or what the model does with `curl`. A policy that refuses is tested on every path, though the one that ships refuses addresses alone.

Limits, beside those in [About network access](../../explanation/network-access.md#looking-afterwards): a host contacted by a program with no trace in a call or a result counts as `model`. Marking a destination as expected on one path makes it known on all, also where a finding on another path is marked as real. `public` and `unnamed` are never known (`recipients.NO_ONE`), or one link that was wanted would switch the rule off for that user.

### Holding an address

With `[security.outbound] url_checks = "hold"`, `task_env.build_task_runtime` gives the checkpoint the policy of `url_policy.for_task`, and `Checkpoint.hold_seconds` is above 0. `allow_all` stays for `record`, for a limited task and for briefing research. A public job is known only from the database, so its policy lets everything through after the first read.

`decide` is the one place, for WebFetch and the browser on both brains. In this order:

1. Not a judged send (`client.is_judged`: a URL of `web_fetch` or `browser` that is no redirect), or no check failed: allow.
2. The user said yes to it in this task (`holds.approved`): allow.
3. The small model clears it: allow, with the reason `cleared`.
4. `holds.ask` stored a question: refuse, `held`.
5. Refuse, `stopped`.

**The checkpoint calls it without its lock**, and a sender waits for `hold_seconds`: 10 seconds, and the model's timeout with `url_classifier` on. Every other ask waits two, and 10 where a site is blocked. A sender learns the number from the daemon alone. For WebFetch it is `WebFetchPolicy.outbound_hold_seconds`, which the CLI's `istota_web` reads from the harness's policy file. For a skill command it is `ISTOTA_OUTBOUND_HOLD_SECONDS`, which goes out of the environment with the socket. In `browser_request` the ask comes before the wait for the browser, or one user's question would stop it for all.

**What counts as given** decides whether an address is checked. `origin.sent_key` compares an address whole, with its fragment, which a page's script can read. Only Istota's own commands can hand over addresses in a fence: `SkillProxy` calls `Checkpoint.skill_started` with the arguments before a command runs, so that a page which repeats them gives nothing, and `skill_printed` with its output. The rows that `feeds` and `bookmarks` print give every address in them, because the link of an entry or a bookmark is in a field of its own, outside the fence. A fence in any other tool result gives nothing. A command could print one itself. `Checkpoint.remembered` takes the memory sections of the prompt as private text.

**A redirect is not judged.** The server wrote it, and it knows no more than the first address told it: the request has fixed headers, and cookies are cleared after every hop.

**The question** is a kind of `whatsapp_skill_requests`, `outbound_url`, and uses the whole approval path of a purchase (`relay/requests.py`, the park in `scheduler.py`). What is its own:

- It is stored while the tool waits, so the tool can say that the user is being asked. Further addresses of the attempt join it, up to `MAX_ADDRESSES`.
- No line of it has `://`, because Nextcloud would open the address to preview it, and no character that a chat would format.
- "Site:" has the host and port that open, in ASCII, and the written form in brackets where it differs. `holds._host` reads the name as a lookup and as a browser does. Where the two differ, as for `ß`, or where no host can have the name, nobody is asked and the address is refused. An address with something before an `@` never gets there: WebFetch refuses it always, and `browser_request` while addresses are held.
- No text that somebody else wrote has a space in it, or a phone could break the line there and show it as a line of the question. A space is `%20` in the address and `␣` in a decoded text. The small model sees the same lines.
- The run after a yes starts from the beginning. `holds.resume_note` puts the addresses into the user half of its prompt, with the actions and the last answer of the run that was stopped and the sentence not to repeat them. They come from `execution_trace`, up to the last question of this kind, and are cut (`_MAX_ACTIONS`, `_MAX_ANSWER_CHARS`). In a shared room the trace has no answer, so the note has the actions alone. The tool's text for `held` tells the model to stop, so that little is done twice. The new checkpoint reads the approval from the request row: `approved`, with both digests right.
- `holds.forget` runs in every pass of the request loop (`requests.cleanup_content`) and clears the address from the request, the task, its events and the private room's row once the task has ended, also when a finding keeps the task. The gate entry in the trace says `OUTBOUND_GATE_TEXT` from the start, since it outlives the task.

**The classifier** is `url_policy.classify`, through `build_narrow_completer` with the origin `outbound_url_check`. It runs in the daemon, so it needs no entry in `web_classifier_calls`. It sees the request, the names of the checks and the address, and nothing that was read or decoded. It is not asked where `private_hidden` failed, where the address was not read whole, or for a task on another provider. Only `SAFE` as the whole answer clears.

**The counts.** A refused ask still counts `would_stop` and its `checks`, so the numbers mean the same in both modes. It is no contact and no bytes, and one of `refusals`. `held`, `stopped` and `cleared` say what became of it. `rules.STOPPED_URL` hits whenever `stopped` rose, whoever named the host. A task that tries many subdomains opens a finding for each, and tells the admins of five.

**A keeper of the account** (`notifications.keepers`) reads it in the bell like any hold of that account, and has no Approve or Decline. **Another admin never reads the question.** The task page and the transcript leave out the model's words once the task has asked something (`confirmation_prompt`), and that stays set after `forget`. The arguments of a call stay, and a WebFetch call has its address in them.

**No log line has an address, a host or a decoded text.** The completer is built with `log_details=False`, since a provider's error can quote the prompt.

Known and left: the SSE readers in `llm/` log up to 100 characters of an event that is no JSON, at DEBUG. After a failover to the other brain, the small model is still asked on the brain the task was made for. A user who quotes the question in a new message copies up to 1,000 characters of it into that message. What an attacker can still do is in [the reference](../../reference/sandbox.md#what-holding-does-not-stop).

`tests/test_outbound_url_corpus.py` has the ordinary addresses, with what each fails. A change to a check is judged by how that list moves.

## Paths left open on purpose

Each of these is known. What a user should take from them is in [About network access](../../explanation/network-access.md#what-this-does-not-protect-against).

- **Attended turns.** As above: H-2 stays open for them by default, and where addresses are held it is narrower and not closed.
- **A host approved for a user's chats or allowed for everyone.** Any program in those turns can send it anything, beside open browsing in the same turn, and only `private_hidden` is left of the checks on its addresses. It is the risk an admin accepts for one named host.
- **What a block does not reach.** [The reference](../../reference/sandbox.md#what-a-block-does-not-cover) has the list. An older release has no `site_rules` and the schema stamp lets it run, so blocks are inactive after a rollback.
- **ntfy and Karakeep.** Their requests go out from the daemon's side, to a server the user named. `sandbox/service_http.py` sends them through `guarded_send`, so a private address needs an `ntfy` or `bookmarks` grant in `[private_hosts]`. A grant covers every port on the host.
- **HEARTBEAT.md `url-health`.** The check runs from the daemon's network, and a task can write the file. It and every redirect hop reach only a host with a `heartbeat` grant in `[private_hosts]`. A grant covers every port and scheme on the host.
- **Delayed egress.** A limited task can write text into memory or a file, and a later attended turn can read it and act on it. A public job's answer is delivered, and may be indexed where a job's output is.
- **`scheduled_job_max_unapproved`.** Under the default `public`, no person reads the text of a public job, and that text is what it can carry out. Under `full` every job has what an approved `open:` gives, so a limited task that can write `CRON.md` can get out of its limits by writing a job. `istota doctor` warns. `limited` asks for both.
- **Grants that survive an edit.** A job's host, endpoint and `skill:` grants are not tied to its text, so an edit keeps them under every setting. It is left open because most edits are the owner's own, made through chat, and an approval asked on each would be clicked through (#984). The owner's pages say that a grant stays.
- **Jobs on `open`.** Every job that existed at upgrade starts on `open` and keeps this risk until its owner narrows it. `istota doctor` counts them under `security.egress_open_jobs`, and warns only for those that run: a disabled or suspended job is a note, since its approval applies again once it starts.
- **What an `open` job reads.** The digest does not cover a workspace file the job follows or a script it runs.
- **WebSearch.** The query reaches the search provider. That is a deliberate disclosure: the provider is not a recipient an attacker can read.
- **Fixed-provider lookups.** `markets` and yfinance lookups carry what the model puts in a symbol to a fixed provider, the same standing as WebSearch.
- **Shared platforms.** Granting `github.com` or `pypi.org` grants a host that also serves attacker accounts. Grants are per host, not per tenant, and the job's page says so.
- **The browser and the devbox once granted.** `skill:browse` and `skill:devbox` are unbounded for that job. A leak cannot be stopped per URL in a browser, since redirects, clicks and forms all send data.
- **No sandbox or network proxy.** WebFetch and the skill gates still apply, and shell egress is then unbounded. With `skill_proxy_enabled = false` nothing sets `ISTOTA_EGRESS_LIMITED`, so the verb rules do not apply.
- **Skill CLIs run host-side.** The CONNECT list does not bound them. A `local` skill is local because the model cannot pick its destination beyond the verb rules, and that survey is not a proof.
- **Mail with a person in the loop.** A held draft may carry private data out once a person approves it. Istota cannot see where an own address forwards to.
- **`ntfy --click` and links in mail to the user.** A URL the model wrote reaches the user's own device and leaves only if they tap it.
- **Credentials a limited task keeps.** A limited task keeps its vault and grants; a wake or a job without a room has only what its owner approved for it ([stored credentials](#stored-credentials)). A placeholder can go only to an approved host, and `istota-credential get` for an entry marked readable returns the value into the task, where it can leave only by an approved host or an open verb.
- **Writers left open on `briefings_config`.** `group run`, `group delete`, `group delivery`, `group revoke-approval`, `schedule set` and `schedule remove` change no prompt or source and stay open under the flag.
- **Pollers.** An already-subscribed feed's poller, `feeds refresh` and `poll` keep fetching. A limited task cannot change what they fetch.
- **A limited job's publish target.** A job runs limited without approval, and `publish_shared_kv` sends its answer to shared KV, from where it reaches other users' briefings. `_publish_result_to_shared_kv` gates on the writer, who has to be an admin, and reads no reach.
- **CRON.md `target`.** It can name a room. `route_checks.refuse_unjoined_rooms` refuses one that the job's user is not in, and a shared room is refused at delivery.

## Residuals

- **The isolated profile is shared.** Credential verbs are refused there. A session that a job opens by typing stays in the profile that every isolated task uses.
- **Browser capacity.** All isolated tasks hold one of two Chrome slots. With two users holding live tabs the isolated profile gets a 503 until a tab passes its ten-minute lifetime. At four tabs in all, a new owner's tab replaces the oldest anywhere. Tasks take turns on the display and do not run in parallel.
- **Other browser identities.** Shared blocks browse under `__system__`, a profile of its own. An own turn in an incognito room keeps the user's profile. `istota user ensure __isolated__` is not refused, though the row is inert.
- **The refusal log is bounded.** It holds 64 KiB for each task and the table 20 rows for each subject, so names can be dropped. A request about the job survives eviction.
- **Ports.** A CONNECT to a granted host on another port is refused and logged as that host, with no port, so the page's Add button offers the name at 443. An owner types `host:port` to grant the endpoint. A refused IP literal is not offered at all.
- **Plain HTTP.** The proxy forwards plain HTTP only through the credential broker, so an endpoint served over HTTP also needs a credential bound to `http://<host>:<port>` with HTTP allowed on its grant. A grant from `[private_hosts]` alone reaches a TLS service.
- **A grant the operator stopped allowing.** It stays on the job's page while the task is refused. The log counts these and names no host.
- **An operator's skill override.** An override of a bundled skill with no `egress` loads as `external`. For a skill with `exclude_memory` that withholds it on a limited task and its exclusion no longer applies, so an override of `briefing` with no field loads dated memories into a limited briefing's prompt.
- **No database.** `reach_for_task` with no database answers the empty set, even for an attended task.
- **A renamed job starts from nothing.** The old name's rows go and the new name has no approvals.
- **A module job's stale rows.** The seed covers `_module.*` rows too, where they do nothing, and the module sync's prefix delete leaves them behind. Doctor does not count them and Settings, Scheduled jobs hides them.
- **Skill jobs.** A cron `skill:` job has no proxy, so its reach is read with no `own_addresses`, and a public `skill:` job's environment holds the index's declared credentials, as every skill job's does. It can run only `browse`, `skills`, `untrusted_input` or `sensitive_actions`, with arguments its owner approved by digest.

## Verify a change

The default suite drives real proxies and real CLIs on the host and checks argv, so it has not executed the sandbox path. `scripts/test-linux.sh` runs the namespace, `uv run pytest -m image -n0` the browser container, and `scripts/test-upgrade.sh` the seed migration over an older release. `uv run pytest -m smoke -n0` runs six more through the shipped scheduler: `tests/smoke/test_public_job_in_stack.py` is an approved public job and its subtask, with no browser container started, and `tests/smoke/test_limited_mail_account.py` is a limited job's mail from a connected account, read from a real mail server. Neither brings up a room. `tests/smoke/test_chat_network_grant.py` reads the proxy's answer in a user's own turn before and after an admin's approval, and in a second user's. Its host is on a private address, so an approved one answers `address_not_public` where the others get `host_not_allowed`. `tests/smoke/test_traffic_finding_in_stack.py` takes one finding from end to end on both brains, from the mail that leaves to an admin closing it. `tests/smoke/test_held_address_in_stack.py` has an address held, approved and looked up, and a neighbour of it held again. WebFetch opens no private address, so it shows the address rule's refusal after the yes, and not an arrival. `tests/smoke/test_blocked_site_in_stack.py` blocks a site that a task reaches and allows another, through the admin routes on both brains, and reads what the proxy, WebFetch and `browse` answer a user's next task.
