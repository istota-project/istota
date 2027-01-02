# Overview of the code

This page is the map of `src/istota/` for someone about to change it: the path a task takes through the code, what each package holds, and the choices that most of the code follows. What the parts do for a user, and what runs where, is in [About how Istota works](../../explanation/architecture.md). The other pages in this section each cover one subsystem.

```mermaid
flowchart TB
    subgraph interactive["Interactive surfaces: a person sends, a reply is expected"]
        talk["Nextcloud Talk"]
        web["Web chat"]
        email["Email (IMAP)"]
        phone["WhatsApp · SMS"]
        repl["CLI / REPL"]
        file["TASKS.md"]
    end

    subgraph automated["Automated triggers: polled, nobody present"]
        cron["CRON.md<br/>(scheduled jobs)"]
        brief["Briefings"]
        wake["Assignment wakes"]
    end

    interactive --> ingest(["ingest_message /<br/>create_task"])
    automated --> poll(["scheduler poll →<br/>create_task"])
    ingest --> queue[("SQLite tasks queue")]
    poll --> queue
    queue -->|"claim_task"| sched["Scheduler<br/>WorkerPool · per-user threads"]

    sched --> fork{"task payload"}
    fork -->|"prompt"| brain["Brain: agent loop<br/>executor + BrainRequest"]
    fork -->|"command"| cmd["Shell command<br/>deterministic · no model"]
    fork -->|"skill"| skill["Skill CLI<br/>deterministic · no model"]

    brain -. "writes JSON" .-> deferred[/"ISTOTA_DEFERRED_DIR<br/>deferred op files"/]
    skill -. "writes JSON" .-> deferred

    deferred -->|"drain (post-success)"| sched
    sched -->|"subtask → create_task"| queue
    sched -. "KG · KV · health · sent-emails" .-> stores[("terminal DB writes<br/>KG · KV · module DBs")]

    brain --> plan["resolve_delivery_plan"]
    cmd --> plan
    skill --> plan
    plan --> out["Transports<br/>Talk · Web · WhatsApp · SMS · Email · ntfy · TASKS.md"]
```

## The path of a task

1. Input arrives from a transport, from an edit of `TASKS.md`, from the CLI, or from one of the scheduler's own checks. See [Messaging](messaging.md) and [Scheduler](scheduler.md).
2. A turn on a room surface is recorded in the room's transcript first. In a room that more than one person reads, the speech gate then decides whether the bot answers, and only an answered turn goes on. See [Rooms](rooms.md).
3. `db.create_task` inserts a row in `tasks` with status `pending`.
4. `WorkerPool.dispatch` starts a `UserWorker` thread for the task's user, and the worker claims the row with `claim_task`.
5. `process_one_task` runs the task's skill, its command, or a model. See [Tasks](tasks.md).
6. For a model task, `execute_task` assembles the prompt in two halves and builds the environment, the sandbox and the tool server. See [Executor](executor.md).
7. `resolve_brain_kind` picks the brain, and `brain.execute(req)` runs it. See [Brain](brain.md).
8. The scheduler checks the result, stores it, applies the deferred writes, and delivers the result to every destination in the plan.

The agent loop is in the brain, not in the executor. With `ClaudeCodeBrain`, which is the default, the loop is Claude Code's, so its improvements arrive with a new version of the CLI. With `NativeBrain` it is Istota's own, in `agent/`. The executor's part is the same either way.

## Layout of the repository

| Path | Holds |
| --- | --- |
| `src/istota/` | The Python package, below |
| `web/` | The web app, in SvelteKit |
| `config/` | The example config, and the text that every prompt starts with |
| `docker/` | The compose files and the images |
| `host/` | The provisioning of the machine, and `istota-stack` for the server and the Mac |
| `ansible/` | An optional role for a machine that an inventory manages |
| `tests/` | The Python tests |
| `testbed/` | What the deployment tests start: stacks, stubs and probes. See [the testbed](testbed.md) |
| `scripts/` | Setup, test runners and the release |
| `docs/`, `docs-site/` | The documentation, and the Docusaurus site that shows it |
| `schema.sql` | The schema of the framework database |
| `pyproject.toml` | The Python packages and the pytest settings |

## Module map

### Input channels

| Module | Purpose |
|---|---|
| `transport/` | Uniform seam over messaging surfaces: `IncomingMessage` / `Transport` protocol / `TransportRegistry` / `ingest_message` (inbound) + `resolve_delivery_plan` (outbound). Eight transports ship — Talk, Web, WhatsApp, Sms, Email, Ntfy, IstotaFile, Repl |
| `transport/talk/inbound.py` | Long-polls Talk conversations, creates tasks, intercepts `!commands`, handles confirmations (the body of `TalkTransport`) |
| `transport/email/inbound.py` | Polls INBOX via IMAP, creates tasks from known senders, downloads attachments (the body of `EmailTransport`) |
| `transport/whatsapp/` | One business phone number behind a provider seam: `whatsapp_cloud` (Meta's Cloud API webhook) or `baileys` (a paired WhatsApp Web session driven by a Node sidecar). Inbound resolves the sender to a user binding; outbound is one message per logical response |
| `transport/sms/` | One service number through Twilio or Telnyx. Signed provider webhooks create tasks; outbound is segment-budgeted and tracked through delivery callbacks |
| `webui/app.py` (`/api/chat/*`) | Web chat: a POST → `ingest_message` creates a `source_type="web"` task; SSE tails `task_events` |
| `repl/` | Interactive terminal loop (`istota repl`); each line is an inline `source_type="repl"` task streamed to the terminal |
| `tasks_file_poller.py` | Watches TASKS.md files for changes, identifies tasks by SHA-256 content hash |
| `cli.py` | Direct task execution (`istota task "prompt" -u USER -x`), supports `--dry-run` |
| `cron_loader.py` | Reads CRON.md (markdown with embedded TOML), syncs jobs to `scheduled_jobs` DB table |

### Tasks and the model

| Module | Purpose |
|---|---|
| `scheduler.py` | Main loop: daemon mode (long-running with WorkerPool) and single-pass mode |
| `executor.py` | Builds prompts, constructs the per-task environment, orchestrates a `Brain`, composes results |
| `brain/` | Pluggable model-invocation backend: `Brain` Protocol + `make_brain` factory, `BrainRequest`/`BrainResult` types, stream events, `ClaudeCodeBrain` (subprocess + stream-json + transient-API retry, its tools on the tool harness), and `NativeBrain` (Istota's in-process agent loop). The native loop's machinery lives in `llm/` (providers and the model catalogue), `agent/` (the loop, with no knowledge of Istota) and `session/` (compaction, retry, results, and the tool implementations both brains run in the tool server). Rooms and CRON.md jobs may pin a kind listed in `[brain] room_selectable`. |
| `sandbox/` | A task's runtime and its boundaries: `task_env.build_task_runtime` (the env, the credential split, the proxies), the bubblewrap mount plan, the tool server, the skill and network proxies, and the `claude` CLI's own proxy and network namespace |
| `context.py` | Selects relevant conversation history using hybrid recent + LLM-triaged approach |
| `rooms/` | The multi-user room model: speech gate, host and guest policy, what a task in a shared room may reach, private replies, the veto |
| `assignments/` | Goals Istota carries across days: the charter, lifecycle, budget ledger and wakes. See [Assignments](assignments.md) |
| `groups/` | Groups of people: membership, roles, archive, the rooms and memory a group owns |
| `relay/` | Questions relayed from one user to another |
| `prompts/` | Loading the operator's persona into the prompt |
| `skills/` | One directory per skill: `skill.md` and, where the skill has one, its CLI |
| `skills/_loader.py` | Loads skill documentation selectively: `always_include`, source types, file types, sticky skills, companions. |

### Storage, state and secrets

| Module | Purpose |
|---|---|
| `db.py` | All SQLite operations: task CRUD, resources, conversation history, state tracking |
| `config.py` | TOML config loading with nested dataclasses, per-user overrides, secret env vars |
| `config_editor/`, `settings_plan/`, `apply.py` | Changing the configuration: the web editor's checks, and the plan behind `istota apply` and `istota snapshot` |
| `credentials/` | The encrypted secret store, the vault import and export, and the credential broker |
| `maintenance/` | Backups, restores, migrators, and the sweepers for worktrees and caches |
| `storage.py` | Workspace path management, user workspace creation, OCS sharing when the workspace is on Nextcloud |

### Memory

| Module | Purpose |
|---|---|
| `memory/sleep_cycle.py` | Nightly orchestration: extracts memories from completed tasks, writes dated files, drives curation and retention |
| `memory/search.py` | Hybrid BM25 + vector search, indexing, and unified chunk retention |
| `memory/knowledge_graph.py` | Temporal entity-relationship triples with validity windows |
| `memory/curation/` | Op-based USER.md curation (parser, ops, prompt, audit) |

See [Memory](memory.md).

### Output and the web

| Module | Purpose |
|---|---|
| `nextcloud/talk.py` | Async HTTP client for Nextcloud Talk API (send, poll, download attachments) |
| `async_runtime.py` | One persistent asyncio loop + one pooled httpx client for all Talk I/O (`run_coro`, `get_talk_client` singleton); started/stopped by `run_daemon` |
| `notifications/delivery.py` | Sends a notice over Talk, email or ntfy, by the user's routing table. Separate from the next two rows, which are the inbox |
| `notifications/store.py` | The `notifications` table: what is waiting on a user, behind the bell. Writing the row and sending the notice are two calls, so a push that reached nobody leaves the row |
| `notifications/sources.py` | One resolver per source of notifications. It returns `None` for an object that is gone, so an item answered over Talk does not stay in the web inbox |
| `events.py` | Task-event-streaming: `TaskEvent`, `EventWriter`, `EventSubscriber` + the `task_events` log that feeds every output surface |
| `consumers/` | Event consumers: `TalkEventSubscriber`, `LogChannelSubscriber`, `PushNotificationSubscriber` |
| `push/` | Native push to the iOS app: devices, APNs, the relay, badges |
| `mail/` | Everything about email that is not a transport: `mail/send.py` is the one way out |
| `i18n/` | Per-user language and the translated strings |
| `webui/` | The FastAPI backend of the web app, the webhook receiver and the setup server. See [Web](web.md) |
| `workspace/`, `search/`, `google/` | The files page, the web search and the Google Drive listing behind it |
| `commands.py` | Surface-agnostic `!command` dispatch (`CommandContext` + registry), handled synchronously across Talk / web / CLI |

### Modules

| Package | Purpose |
|---|---|
| `feeds/` | RSS, Atom, Tumblr, Are.na, and mail from a Gmail label, an address or a folder of a mail account: poller, per-user SQLite, routes, OPML |
| `health/` | Body stats, lab panels, biomarker trends, Garmin sync, immunizations, medical history |
| `location/` (+ `location/logic.py`) | GPS pings, place detection, visit logging, cluster discovery |
| `money/` | Accounts, transactions, invoices, work log, portfolio, tax estimate |
| `wallet/` | Payment cards, purchase approval and private checkout fills |
| `briefings/` | Personal and group briefings: per-user SQLite, source resolvers, generation, reader and settings routes |

### Other parts

| Module | Purpose |
|---|---|
| `permissions.py` | What an admin lets a person do beyond a plain account (`develop`): the one reader, `may`, and the one writer, which stops a person's tasks when a permission is taken away |
| `heartbeat.py` | Evaluates health checks from HEARTBEAT.md |
| `shared_file_organizer.py` | Scans for files shared with the bot, auto-organizes by owner |
| `nextcloud/` | Nextcloud OCS + WebDAV client: `_http.py` holds the shared plumbing (`ocs_request`, `dav_request`, `OcsError`); `compat.py` keeps variants that return `None` instead of raising, for four best-effort paths |
| `nextcloud/user_metadata.py` | Reads each user's name, time zone and address from the Nextcloud OCS API at startup. An address is stored in a new profile or not used |
| `relics/` | Pages Istota makes for a user: the file and row, the script put in front, the headers that confine a page, who it is shared with, the routes |
| `sharing/` | Shared with Istota over open protocols: ICS feeds, Istota's own calendar, Open Cloud Mesh |
| `devbox/` | The daemon's side of the development container: the exec transport and the per-user credential proxy |
| `reading/` | Feed posts and mail made readable and safe to show: the cleaner, each newsletter publisher's own parts, the sanitizer, quoted history, a mail as its sender designed it. See [the reading engine](reading.md) |
| `browser/` | Admission to the browser container, its profiles, and rendering a document to an image |
| `outbound/` | The checkpoint that senders ask before something leaves a task, and the record of where tasks sent |
| `usage/` | Token and cost figures per attempt, and the plan's rate-limit windows |
| `doctor.py` | The runtime self-check |
| `setup_wizard.py` | First-run setup inside the image |
| `lib/` | Small helpers that import nothing from `istota` |
| `logging_setup.py` | Centralized logging configuration (console, file, rotation) |

## Browser container

The headless browser runs in its own container (`docker/browser/`), the stack's optional `browser` service: Google Chrome driven over a Flask API, with VNC to watch it:

| Module | Purpose |
|---|---|
| `browse_api.py` | Flask API endpoints: `/browse`, `/screenshot`, `/extract`, `/render`, `/render-document`, `/interact`, `/evaluate`, `/challenge`, `/sessions/<id>` (get, delete), `/instances`, `/state` (get, delete), `/health` |
| `render.py` | Deterministic rendered-DOM to markdown conversion, keeping links and their position |
| `pool.py` | Browser instances and the lifetimes of their Chrome, Xvfb and VNC processes |
| `egress_proxy.py` | Chrome's only way out of the container: a forward proxy that applies the SSRF rule to every resolved address and sends the hosts of `[vpn]` through the VPN, by their named exit where they have one, or directly while it is suspended and set to fail open. Each named exit has a listener of its own for a read with `exit` |
| `document_render.py` | `/render-document`: a self-contained HTML document the daemon sends, rendered to a PNG |
| `browser_server.py` | Serves status calls while browser work stays on the main thread |
| `pdf_text.py`, `pdf_child.py` | Text from a PDF, read in a child process |
| `text_budget.py` | Windows of characters for long text and markdown answers |
| `visual.py` | Clicking a point on a screenshot: picture pixels to X11 screen pixels |
| `chrome.py` | Chrome process lifecycle and CDP connection management |
| `browsing.py` | Human simulation: Gaussian mouse movements, Bezier curves, scrolling patterns, captcha detection, and the hint that a page looks like a block notice |
| `xdotool.py` | X11 input helpers for CDP-free browser interaction |

Chrome runs with no extension and no scripts injected into pages. Patchright connects lazily over CDP for content extraction. Navigation uses xdotool keystrokes into the omnibox rather than CDP commands, so no debugger is in the navigation path, and clicks go through X11 rather than CDP input events. Human simulation moves the mouse along Bezier curves with Gaussian-jittered pauses and scrolls before content is read.

The X display is shared with whoever has the console open, and its state outlives them. `xdotool.clear_blocked_input` runs before every navigation and every X11 action: it releases held buttons and keys and closes dialogs, which are modal and can sit unseen behind the browser window, since the display has no window manager. Only a navigation also closes an open menu, because before any other action the menu may be one the task opened.

## Design decisions

- **A plain Nextcloud user, not a bot account.** On Nextcloud the bot is an ordinary user, so files, calendars and Talk work over the standard protocols and the server needs no special setup.
- **Configuration a user edits is a file.** Jobs, health checks, briefings and memory are markdown files in the user's workspace. The persona is the operator's, one file at the file root.
- **Functions over classes.** Most code is module-level functions on plain data. Classes hold state that outlives a call: `TalkClient`, `UserWorker`, `WorkerPool`.
- **Degrade, except for the sandbox.** Memory search falls back to keyword search without sqlite-vec, and a failure to index never fails a task. On Linux a daemon that cannot build its sandbox refuses to start. Only a development checkout on macOS (`istota serve`) runs without one.
- **Confine the environment, not the tools.** The model has its tools. Credentials are taken out of the environment and used through the skill proxy, and every tool runs in the sandboxed [tool server](executor.md#security-functions).
- **Workers per user.** Each user has their own worker threads per queue, so one user's slow task does not hold up another's until the install's own worker limits are reached. In a shared room, a foreground task waits for the one before it, whoever sent that.
- **Writes are deferred.** No database is reachable in the sandbox, so skills write JSON files that the scheduler applies after the task succeeds. A skill CLI behind the proxy runs on the host and could write directly. It defers too, so that a write lands only if the task succeeds. See [deferred writes](scheduler.md#deferred-db-operations).
