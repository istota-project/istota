# Development setup

This guide shows you how to set up a checkout, run Istota from it, and try a whole deployment on a Mac. You can use it to work on a fork; Istota itself [does not accept pull requests](../explanation/contributions.md).

## Prerequisites

- [uv](https://docs.astral.sh/uv/). It uses Python 3.12, which `.python-version` names, and downloads it if you have none
- `gitleaks` 8.19 or later, for the scan of each commit
- Bash 4.4 or later as the first `bash` on your `PATH`, for the same scan. macOS has 3.2, so install one there with `brew install bash`
- Node.js, if you change the web app or the documentation site

Some work needs more. [External tooling](#external-tooling) has the list.

## Install

```bash
git clone https://github.com/istota-project/istota.git
cd istota
scripts/setup.sh
```

The script switches on the [commit scan](#enable-the-pre-commit-scan) and installs the packages with `uv sync --extra test`. If you have no `config/config.toml`, it copies it from `config/config.example.toml` and makes its database, `data/istota.db`. It leaves a config that you already have alone, and its database too.

The `test` extra is everything the test suite needs. A bare `uv sync` is not enough. To try the features with heavy packages by hand, use `uv sync --all-extras`. [Testing](testing.md#what-to-install) says what each costs.

A skill whose packages are missing is left out of the prompt. `!skills` in chat shows which are available.

## Enable the pre-commit scan

This repository is public, so each commit and its message are scanned for credentials and private data. The hooks are in the repository, and each clone has to switch them on:

```bash
brew install gitleaks bash                           # On Linux, see the page below
git config core.hooksPath .githooks                  # scripts/setup.sh does this too
cp .private-data-local.example .private-data-local   # Ignored by git. Add your own terms
```

See [Secret scanning](secret-scanning.md).

## The edit-run loop on a Mac

A Mac checkout runs Istota as one unsandboxed process on loopback, which is what `istota serve` is for. It is a development loop, not a deployment: there is no bubblewrap on macOS, so nothing confines a task, and the web app skips sign-in.

The process needs a config you [write by hand](#initialize-by-hand); `istota setup` only runs inside the stack's image and refuses here. A minimal one for this loop sets `[web] auth = "none"`, `[security] sandbox_enabled = false` and `skill_proxy_enabled = false`, and names one user under `[users.<id>]`. With `auth = "none"` the admin pages open without an admins file, but shared briefing blocks and other shared writes need one: name it with `ISTOTA_ADMINS_FILE` and put that user in it.

```bash
uv run istota init               # create the database the config names
uv run istota serve              # scheduler + web app at http://127.0.0.1:8766/istota
npm --prefix web run dev         # optional: the Vite dev server, proxying the API to :8766
```

`serve` serves `web/build` when it exists, so `npm --prefix web run build` is the other way to see frontend changes.

A config elsewhere than the checkout's `config/config.toml` is named with the global `-c`, which goes before the subcommand: `uv run istota -c ~/.config/istota/config.toml serve`.

To run what operators run, sandbox included, use the Lima VM from the [Mac install](../how-to/install/install-on-a-mac-from-the-command-line.md). `scripts/test-vm.sh` drives the same template for the `vm` test tier.

## A full deployment on a Mac

The [local VM](../how-to/install/install-on-a-mac-from-the-command-line.md) has the same shape as a server: the istota stack on a Debian 13 VM, set up by `provision.sh` and managed by `istota-stack`, sandbox included. A throwaway VM built from a checkout is therefore the way to try a whole deployment by hand, first-run setup included, before a release. Give it its own instance name so it never touches an install you already run. The name also keys its state file under `~/.config/istota-stack/` and its Keychain entry.

```bash
export ISTOTA_LIMA_INSTANCE=istota-try
export ISTOTA_MAC_BIN_DIR="$(mktemp -d)"   # keeps an installed istota-stack from being replaced
host/mac/istota-stack create --repo "$PWD" --workspace ~/IstotaTry --port 8181
```

`create` with a signed `--tag` copies that release's `istota-stack`, `istota` and Lima template over an install it finds in `~/.local/bin`, even when run from a checkout; the empty `ISTOTA_MAC_BIN_DIR` keeps it away from an install you already run. `--repo` mounts the checkout read-only, provisions from it at every boot, and installs `update --unsigned latest`, or the `--tag` you give, rather than a signed release. The first `create` builds the images and takes several minutes, then opens the setup page in the browser; `--terminal-setup` asks the questions in the terminal instead. Give the VM a `--port` no other install holds (8181 above; `create` refuses a held one). The setup page and the web UI both use that port. Without `--cpus`, `--memory` or `--disk`, `create` makes a new VM with 4 CPUs, 4 GiB of memory and a disk of up to 40 GiB, without asking, and refuses one with less than 25 GiB free under `LIMA_HOME`; `set-size` changes a made VM.

To try the re-run, `host/mac/istota-stack setup --web --force` opens the page again over the configured stack, and Ctrl-C in the middle puts the previous setup back and starts the stack.

Remove it with `host/mac/istota-stack destroy --purge`, which asks you to type the instance name and deletes the VM, the workspace folder, the Keychain item (service `istota.local`, account `secret-key-istota-try`) and the state file `~/.config/istota-stack/istota-try.env`. A plain `destroy` leaves the last three.

This is a manual run. The `vm` test tier (`scripts/test-vm.sh`, instance `istota-vm-1`) is the automated one. It makes its VM with `limactl` and not with the Mac's `create`, so it covers what happens in the VM and not the Mac's script.

## Initialize by hand

A config in the checkout.

```bash
uv run istota init               # Create database from schema.sql
```

Create `config/config.toml` from `config/config.example.toml` and fill in what your test setup needs. Commands run from the repo root load it ahead of anything under `~/.config/istota/`.

`istota serve` reads secrets from an env file, separate from the config. With no `-c` it reads `~/.config/istota/istota.env`, even when the config it loads is the checkout's. With `-c` it reads the `istota.env` beside the named config, which for `-c config/config.toml` is `config/istota.env`, a path `.gitignore` does not cover. `--env-file PATH` overrides both, and keeps the secrets out of the checkout: `uv run istota -c config/config.toml serve --env-file ~/.config/istota/istota.env`.

## Run

```bash
# Execute a single task, for a user your config names
uv run istota task "Hello" -u alice -x

# Show the assembled prompt without a model
uv run istota task "Hello" -u alice -x --dry-run

# Process every pending task, then exit (--once stops after one task)
uv run istota run

# Start the scheduler daemon
uv run istota-scheduler
```

[`istota`](../reference/cli/istota.md) has every command, and [the layout of the repository](internals/overview.md#layout-of-the-repository) says where the code is. Before you commit, run the [tests for your change](testing.md).

## External tooling

These programs are not Python packages:

| Tool | For | Needed |
| --- | --- | --- |
| `claude` CLI | Claude Code execution engine | for the `claude_code` brain, the default; not for `[brain] kind = "native"` |
| `rclone` | Nextcloud file access, when testing against a Nextcloud | optional |
| `bwrap` (bubblewrap) | Filesystem sandbox (Linux only; the image has it) | optional on a dev host |
| `tesseract` | Text in images: the `transcribe` skill, and the automatic pass over every image attachment | optional |
| Docker | The image, smoke and full test tiers | optional |
| Lima | The `vm` test tier, and the stack on a Mac | optional |
| Node.js | The web app and the documentation site | optional |

## Dependencies

`pyproject.toml` lists every package. The core ones are always installed:

| Package | For |
| --- | --- |
| `httpx`, `requests`, `urllib3` | HTTP |
| `certifi` | The CA roots both HTTP clients trust |
| `h11` | Reading HTTP/1.1 in the credential broker |
| `croniter` | Cron expressions |
| `babel` | Dates and languages |
| `click` | Command lines of some skills and modules |
| `cryptography` | The encrypted store of credentials |
| `pyrage` | The encryption of backups |
| `Pillow`, `pillow-heif` | Preparing each image attachment for the model |
| `openpyxl` | Bank statements in XLSX |
| `segno` | The QR code of `istota whatsapp pair` |
| `tomli`, `tomli-w`, `pyyaml` | Reading and writing TOML, and reading YAML |

Each extra adds a feature. Install one with `uv sync --extra <name>`:

| Extra | For |
| --- | --- |
| `calendar`, `contacts`, `email` | CalDAV, CardDAV and IMAP |
| `web`, `location` | The web app, and location with its receiver |
| `feeds`, `money`, `markets`, `garmin` | Those modules. `garmin` needs Python 3.12 |
| `transcribe`, `whisper` | Text in images, and speech |
| `memory-search` | Search by meaning in memory |
| `signaling`, `whatsapp`, `push` | Those channels |
| `sms` | Nothing: SMS needs no extra. The name is there for installs that ask for it |
| `vault` | Import and export of KeePass files |
| `local` | A small set: `web`, `feeds`, `calendar`, `email`, `markets` |
| `all` | Every feature |
| `test` | `all` without `memory-search` and `whisper` |

What only the tests need is in the `dev` group, which `uv sync` always installs. The documentation site uses npm: see [Writing documentation](writing-documentation.md#build-and-check-the-site).

The three npm projects, `web/`, `docs-site/` and `docker/whatsapp-baileys/`, set `min-release-age=7` in their `.npmrc`. An `npm install` or update there picks no release younger than a week, and one that names such a release fails as if it did not exist. `@minot/*` in `web/` is exempt. What a lock file pins already is not affected. Pass `--min-release-age=0` for an urgent fix. npm before 11.10 ignores the setting.

Without the `transcribe` extra or the `tesseract` program, the model still sees each image, and the prompt says `OCR unavailable` in place of the text. Tesseract reads the languages whose data is installed (`tesseract --list-langs`): English alone with Homebrew's `tesseract`, all of them with `tesseract-lang` beside it.
