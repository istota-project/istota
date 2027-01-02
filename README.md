<p align="center">
  <img src="web/static/logo-512.png" alt="Istota's octopus mark" width="160">
</p>

<h1 align="center">Istota</h1>

<p align="center"><strong>An open-source personal operating system with an AI agent and a first-class web UI.</strong></p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/github/license/istota-project/istota" alt="EUPL-1.2 license"></a>
  <a href="https://github.com/istota-project/istota/commits/main"><img src="https://img.shields.io/github/last-commit/istota-project/istota?logo=github" alt="Last commit"></a>
  <a href="https://istota.cynium.com/docs"><img src="https://img.shields.io/badge/docs-istota.cynium.com-blue" alt="Documentation"></a>
</p>

<h3 align="center"><a href="https://demo.istota.cynium.com/">Try the live demo</a></h3>

<p align="center">The real web app, filled with the life of a made-up user. No account needed.</p>

<p align="center">
  <a href="https://demo.istota.cynium.com/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset=".github/images/demo-chat-dark.webp">
      <img src=".github/images/demo-chat-light.webp" alt="Web chat in the demo: Istota lists the day's appointments, an unpaid invoice and a suspicious mail, and asks for approval to delete that mail" width="900">
    </picture>
  </a>
</p>

Istota runs on your own server or in a VM on your Mac. It combines chat, persistent memory, background jobs, and web applications for feeds, briefings, health, location, and money. The agent works across these through a maintained set of tools, with filesystem isolation, network restrictions, and credential handling enforced by the runtime. You choose the model and the services it can access.

Istota has been in active development since January 2026. The application, task history, and personal records live on infrastructure you control, and the installer brings up a working system.

[Demo](https://demo.istota.cynium.com/) · [Documentation](https://istota.cynium.com/docs/) · [First steps](docs/tutorials/first-conversation.md) · [Security model](docs/explanation/security.md) · [Changelog](CHANGELOG.md) · [EUPL-1.2](LICENSE)

## Install

Choose a fresh Debian 13 machine dedicated to Istota, or an Apple silicon Mac, where Istota runs in a Linux VM of its own. Both run the same container stack and Linux task sandbox. The machine must be dedicated because the container gets the access bubblewrap needs to build the sandbox, which is only acceptable with nothing else on the host. Have a model backend ready: an Anthropic or OpenRouter API key, or a Claude subscription token. Nextcloud is optional.

### Server

On a dedicated Debian 13 VM, VPS, or bare-metal machine:

```bash
curl -fsSL https://raw.githubusercontent.com/istota-project/istota/main/install.sh -o install.sh
less install.sh
sudo bash install.sh --server
```

The installer verifies a signed release tag, provisions the machine, builds the images, and prints an address and one-use code for browser setup. The setup page configures your first user, model, storage, and connections, then starts the stack. The setup page uses a self-signed certificate, so your browser warns before opening it; compare the certificate's fingerprint with the one the installer printed. Add `--terminal-setup` to use the terminal wizard instead.

[Install on a server](docs/how-to/install/install-on-a-server.md)

### Local on a Mac

Requires a Mac with Apple silicon (M1 or later); Intel Macs are not supported. The Mac app needs nothing else installed: [download it](https://stacks.cynium.com/istota-mac/download.html), drag it into Applications and open it. It needs macOS 14 or later and 25 GB free. It carries the VM's disk, the images and a signed release, walks you through setup in its own window, and updates from the menu bar.

[Install the Mac app](docs/how-to/install/install-the-mac-app.md)

To run the same VM from the command line instead, you need Lima 2.3 or later. With Homebrew installed:

```bash
brew install lima
curl -fsSL https://raw.githubusercontent.com/istota-project/istota/main/install.sh -o install.sh
less install.sh
bash install.sh --local
```

Run this as your normal user. It creates a dedicated Debian VM and opens setup in your browser (`--terminal-setup` runs it in the terminal). The web app is available at `http://127.0.0.1:8080/istota/`. Your workspace is `~/Istota`, accessible from Finder; databases stay inside the VM, with snapshots written to the workspace. A copy of the credential master key is stored in your login Keychain.

Either way, Istota answers only on the Mac itself. To open it from a phone or another computer, [give it a public address](docs/how-to/operate/reach-a-local-install-from-outside.md) through a Cloudflare tunnel or one of your own.

[Install from the command line](docs/how-to/install/install-on-a-mac-from-the-command-line.md)

The older standalone single-user install was removed. The Mac app offers to import one at first run, and `istota-stack import-standalone` moves an existing one into the local VM; see [how to move from the standalone install](docs/how-to/install/move-from-the-standalone-install.md).

### After setup

Start in web chat; [Your first conversation with Istota](docs/tutorials/first-conversation.md) leads you through it. Chat, memory, task execution, and scheduling are included. Modules are on by default; turn off any you don't use, and connect accounts for email, calendars, Git servers, or other external services. Their integrations ship with Istota; you still supply the accounts and credentials.

Use `sudo istota-stack update` on the server or `istota-stack update` on the Mac to install the newest signed release. Updates build on your machine and preserve configuration and data. `istota-stack rollback` (with `sudo` on the server) returns to the previous release when its image can read the current database.

Istota is pre-1.0 software. Configuration and schemas can change between releases; read the [changelog](CHANGELOG.md) before upgrading. A server can keep background jobs running around the clock. A local VM pauses while the Mac sleeps.

## A complete system around the agent

The applications hold your records, the scheduler runs background work, and the agent uses their tools under a shared permission model, with documented interfaces and ways to inspect the result.

- **A maintained toolset.** Calendar, email, files, browsing, memory, scheduling, and the native modules ship with documented commands. You do not need to assemble a plugin collection to get the basic system working. Executable skills share the `istota-skill <skill> <command>` interface, with user scoping and credential access enforced behind it.
- **Durable tasks.** Requests enter a SQLite queue before execution. Task status, retries, confirmations, cancellation, streamed events, and usage records follow the request. Separate foreground and background workers keep scheduled work from occupying every conversational worker.
- **Work between conversations.** Reminders, recurring prompts, briefings, and heartbeat checks run through the scheduler. Repeatable operations can run as scheduled commands without calling a model. An admin can also hand the agent an [assignment](docs/how-to/automate/give-istota-an-assignment.md): a goal it works on over days, within a budget and an agreed charter.
- **Memory you can inspect.** Markdown memory, conversation search, a temporal knowledge graph, and reusable playbooks carry context between tasks. Facts have dates, and a corrected one is kept as history. Memory is scoped to users, rooms, and groups.
- **Code under your own account.** Connect GitLab, GitHub, Gitea, or Forgejo, and the agent can clone, push, open merge or pull requests, and work with issues and CI there. Admins have this permission and can give it to other users. See [how to connect a Git account](docs/how-to/connect/connect-a-git-account.md).

The toolset is extensible. Users can add their own instructions to a skill, and operators can replace a skill's instructions or add a custom skill as a plugin, with or without a program. See [which way fits what you want](docs/how-to/extend/index.md), the [list of skills](docs/reference/skills.md), [per-skill overlays](docs/how-to/extend/adjust-a-skill.md) and [skill plugins](docs/explanation/plugins.md).

## A web UI for the work and its records

The responsive SvelteKit web app is a primary interface. Use chat to delegate work, then use the module pages to inspect and edit the underlying records. The [demo](https://demo.istota.cynium.com/) has all of these areas except administration; it has no model behind it and saves nothing.

| Area | What is included |
| --- | --- |
| Chat | Rooms, streamed replies, attachments, message replies, task progress, approval requests, and voice notes, which are transcribed on your own machine. |
| Feeds | One reader for RSS and Atom feeds, Tumblr blogs, Are.na channels, and newsletters from a Gmail label, a folder of a mail account, or an address of their own. All posts are in one list by date, with shared categories, stars, and search, and OPML import and export. |
| Briefings | Saved briefings assembled from sources such as feeds, newsletters, calendars, and the web. |
| Health | Measurements, lab reports, biomarker trends, medications, conditions, visits, immunizations, source documents, and Garmin data. |
| Location | Maps, GPS history, detected visits, and saved places. |
| Money | Beancount ledgers with statement import, categories and rules, financial reports, portfolio history, invoices, work records, and quarterly tax estimates for the self-employed in the United States. |
| Groups | A notebook, files, rooms, and briefings that a set of users shares. |
| Files and relics | A file browser with previews and editing, and relics: pages, dashboards, and small apps the agent makes for you, which you can open on a phone and share with other users, with groups or by link. |
| Search and notifications | Search across configured sources and an inbox for failures, pending work, and other items that need attention. |
| Settings and administration | Preferences, connections, credentials, email, scheduled jobs, assignments, and wallet; for admins, service health, usage, logs, network access, and configuration editing. |

The record views and ordinary module operations work without a model call. The agent can query several modules in one task: prepare a meeting brief from calendar events and correspondence, compare a trip's visits with its expenses, or turn unread feeds into a morning briefing. See the [web interface](docs/reference/web-interface.md) documentation.

You can also reach the agent through [email](docs/reference/messaging/email.md), [WhatsApp](docs/reference/messaging/whatsapp.md), [SMS](docs/reference/messaging/sms.md), [Nextcloud Talk](docs/reference/messaging/talk.md), or the [CLI](docs/reference/cli/istota.md). These use the same task system; each external service needs its own connection setup. The agent answers in the language you write in; the web app is in English.

## Isolation and credential handling

The supported deployment runs on a dedicated Linux machine or VM. Inside it, the task sandbox limits what model-driven tools can reach.

- **Filesystem isolation.** Bubblewrap exposes the task's allowed workspace and resources. Framework and module databases are hidden from sandboxed processes; access goes through user-scoped operations outside the sandbox. A Linux deployment refuses to start if it cannot build the sandbox.
- **Network isolation.** Sandboxed processes have no direct network access. Outbound connections pass through a proxy with an allowed destination list. A scheduled job starts with either your data or the open web, and gets both only if you or the operator allow it. A user can ask an admin for a site their chats cannot reach. Host-side skills, web fetching, and browser services have separate access policies, described in [network access](docs/explanation/network-access.md).
- **A record of what leaves.** Admins can see which sites tasks contacted, whom they wrote to, and whom they shared something with. The contents are not recorded. Admins are notified when something looks odd. An operator can also have Istota ask before it opens a web address that may carry something private.
- **Credential separation.** Skill credentials are injected into host-side operations. The credential broker lets sandboxed tools use placeholders that are replaced with secrets only for authorized destinations. Broker and reveal enforcement are on by default; explicitly readable entries are an exception.
- **Resource containment.** Task cgroups bound memory, CPU, and process use. With the optional devbox enabled, development builds run in a separate per-user container. Tasks receive no Docker socket.

These controls limit the damage a mistaken or manipulated model can cause. They do not make every permitted action correct or prevent data from leaving through an authorized service. Confirmation requirements and service permissions still matter. The operator controls the host and remains trusted.

On a Mac, these controls run inside the Lima VM. Running the development server (`uv run istota serve`) directly on macOS does not provide the same isolation.

Read the [security model](docs/explanation/security.md) and [how credentials are kept from the model](docs/explanation/credentials.md) for the boundaries and exceptions.

## Emissaries

The agent's standing instructions include [`emissaries.md`](config/emissaries.md), a set of principles for how a personal agent acts for its user and toward the people it deals with on that user's behalf. They begin with what the agent is for: to help its user thrive by that user's own goals, with every decision left to the user. They sit before the persona, apply to every user, and cannot be overridden per user. An operator can turn them off, and briefings skip them.

- **Private counsel, public accountability.** In private, the agent may disagree and say so. What it does in public stays traceable to something its user decided. It commits them only to what they named, and asks first when it would have to infer.
- **Obligations to third parties.** The agent does not lie to the people it deals with, claim to be human when sincerely asked, or demean, manipulate or exploit anyone. It may leave something out or decline to answer. The user cannot instruct it out of these.
- **Access is not license.** The agent looks at what a task needs and no further, and tells others only what the user asked it to or the task plainly requires.

The principles shape the agent's judgment; the sandbox, credential handling, and confirmation requirements enforce the boundaries a prompt cannot. See [persona and emissaries](docs/explanation/persona-and-emissaries.md) and the [Emissaries framework](https://github.com/istota-project/emissaries).

## Your data and your model

Istota requires no Istota cloud account or hosted control plane. Records live in SQLite, plain files, and formats such as Markdown, JSON, CSV, and Beancount. You can inspect, back up, and move them with ordinary tools. Nextcloud can provide files, calendars, contacts, login, and Talk; a local workspace works without it.

Two main model paths are supported:

- **Claude Code:** the Claude Code CLI runs the agent loop.
- **Native brain:** Istota runs the loop against Anthropic's API, OpenRouter, or any OpenAI-compatible Chat Completions endpoint, such as a local model server. A local server is configured after setup. The model and endpoint need compatible tool calling; model quality and supported modalities affect which tasks work well.

Changing the backend leaves your application data and task system in place. On the native brain, an admin can also move a single room or job to another provider that the operator has listed. A hosted provider receives the prompts and tool results sent to it. A local model keeps those inference requests local; connected services still receive the traffic needed to use them.

See [choosing a model provider](docs/how-to/connect/choose-a-model-provider.md) and the [`[brain]` reference](docs/reference/configuration/models-and-brain.md#brain). A model server on the Mac itself also needs the local VM's explicit [host-port allowance](docs/how-to/operate/manage-the-mac-vm.md#reach-a-service-on-the-mac).

## One install for several people

Each user has separate files, credentials, personal memory, module data, and task queues. User identity follows a request through intake, sandbox setup, skill calls, and delivery.

Shared rooms and groups make collaboration explicit. In shared chat rooms, personal memory is withheld from the prompt. A member's turn runs with that member's full reach; a guest's turn runs as the host and reaches nothing of the host's. Sharing a room is therefore a deliberate audience choice. Email thread rooms differ: a correspondent's admitted mail runs as the host with the host's `USER.md` and a short list of tools, and no memory recall.

See [shared rooms](docs/reference/shared-rooms.md) and [groups](docs/reference/groups.md).

## Development

The backend and task runtime are Python; the web app is SvelteKit with a FastAPI backend. Docker Compose and host scripts define the deployment. An optional Ansible role manages installations from an existing inventory.

```bash
uv sync --extra test
npm --prefix web ci
```

Start with the [development setup](docs/development/setup.md), [overview of the code](docs/development/internals/overview.md), and [testing guide](docs/development/testing.md). Linux sandbox and deployment changes have dedicated test tiers; the ordinary unit suite does not exercise those boundaries.

## Contributions

Istota is open source, but it does not accept pull requests or patches. It is a small project, and time spent on reviewing and managing contributions is time not spent on Istota. Other open source projects are overwhelmed by automated submissions, and backdoors have reached widely used software through changes that looked helpful, as with xz and anacron. Istota holds personal records and credentials, so we do not take that risk.

You are free to fork it under the license, and to write and publish [skill plugins](docs/explanation/plugins.md) without anyone's approval. [About contributions](docs/explanation/contributions.md) has the full reasons and the projects that decided the same.

To report a security hole or a bug, write to [istota@cynium.com](mailto:istota@cynium.com).

## License

[European Union Public Licence 1.2](LICENSE), a reciprocal open-source license.

---

© 2026 [Stefan Kubicki](https://kubicki.org) · A [CYNIUM Lamplight](https://lamplight.cynium.com) release <!-- private-data-ok -->
