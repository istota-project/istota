# Testing

Istota uses TDD with pytest and pytest-asyncio. The Python suite is under `tests/`; the frontend has its own vitest suite under `web/`.

Almost all of those tests assert against Python objects on a developer's host, which for most people is macOS. That is the right default and it has one blind spot: it cannot observe what actually runs in production — a built image, a rendered `config.toml`, a `PATH`, a bubblewrap namespace. The seven discretionary tiers under "Deployment tiers" below cover that, and none of them runs unless you ask for it.

## What to install

A bare `uv sync` is never right. It installs the base dependencies only, and everything the suite needs from `[project.optional-dependencies]` is left out — `click` from `money`, `fastapi` from `location` and `web`, and six other groups. The result is several hundred `ModuleNotFoundError` collection errors, which is a big enough number to read as a catastrophic regression from whatever change is under test rather than as a missing package. A full run that comes back with hundreds of failures is an environment fault until proven otherwise: read one traceback before touching the diff.

`uv sync --all-extras` is the simple answer, and costs about 1.1 GB in the venv. The suite does not need most of that. It runs clean, every marker deselected, on the `test` extra, which is `all` minus the two heavy ML ones, at 291 MB:

```bash
uv sync --extra test
```

That is what `scripts/setup.sh` and `docker/test/Dockerfile` install. It is defined once in `pyproject.toml` because there is no way to subtract an extra from `all`, and a fifteen-item list repeated across a setup script, a Dockerfile and two documents is a list that drifts.

The difference is `memory-search` (torch, sentence-transformers) and `whisper` (faster-whisper, av, onnxruntime). Every heavy import in `src/` sits inside a function rather than at module scope, deliberately — `memory/search.py` imports `sentence_transformers` and `sqlite_vec` in the functions that use them, and the whisper skill goes further and imports `faster_whisper` in a subprocess — so nothing needs either extra to collect. The one test that needs one at run time carries the `ml` marker.

Prefer `--extra test` wherever the venv is per-worktree or per-container, since the difference is paid again on every checkout. Prefer `--all-extras` on a long-lived developer host, where it buys the `ml` test and the real libraries for hand-testing at a cost you pay once. `istota[test]` is not a deployment shape: `local` and `all` are the ones to install the bot with.

Two rules keep this from decaying, both enforced by `tests/test_lean_install.py`:

- **A test-only dependency goes in the `dev` group, never in an extra.** `jinja2` (the old role's template tests) and `psutil` (`emit_scheduler_stats`, `test_talk_leak`) used to arrive as a transitive of mkdocs, torch and faster-whisper. They looked declared from inside a full install and were missing from every lean one, so a lean install reported eight collection errors and two failures with no visible connection to a missing package. The check used to be a hand-written pair per package, which is why `pyyaml` was the same bug a third time — eighteen test files imported it and nothing declared it, on `caldav`'s coattails. Both directions are now a sweep over every package the test suite imports, resolved against what `uv sync --extra test` installs rather than against any declaration anywhere, so the fourth one fails here instead.
- **No test imports a heavy package at module scope.** A marker is applied during collection; a module-scope import fails *at* collection, so the `ml` marker cannot rescue it. The sweep in `test_lean_install.py` names the offending file instead.

## Running tests

```bash
scripts/qtest uv run pytest                                  # the default suite
uv run pytest tests/test_doctor.py                           # one file, no semaphore needed
uv run --with pytest-cov pytest tests/ --cov=istota --cov-report=term-missing  # coverage
```

pytest-cov is in no extra and not in the `dev` group, so the coverage run adds it for that one command with `--with`.

A change closes on the test files that cover it plus `ruff`, not on the full suite; the full suite runs only when someone asks for it. The Verification section of `AGENTS.md` is the rule.

`addopts` in `pyproject.toml` pins `-n auto`, so the suite runs under pytest-xdist by default. New tests must be order-independent. `-v` is only readable with `-n0`, since xdist interleaves worker output. For a local edit loop use `scripts/qt`, below — **not** a bare `--testmon`, which this repo's `addopts` silently disables.

### The edit loop: `scripts/qt`

```bash
scripts/qt                     # only the tests your change affects
scripts/qt --full              # the whole suite, refreshing testmon's data
scripts/qt tests/test_db.py    # scoped, still incrementally
```

The full suite took about two minutes on a developer machine when the figures below were measured; at about thirty thousand tests it is now closer to eight (read the figures as the shape rather than as thresholds). It is **throughput-bound across every core** — roughly 740s of CPU over 110s of wall at that measurement, with no long pole (the slowest single test is 5s). Measured consequences: xdist's `worksteal`, `loadfile` and `loadscope` are all *slower* than the default `load`; gating the twenty slowest infrastructure files removes 1,179 tests and 4% of the wall time; and making individual tests cheaper backfires if it trades CPU for I/O. There is no version of "make the suite faster" that pays. The only lever is running fewer tests.

`scripts/qt` is that lever. pytest-testmon records which tests executed which source lines, so an ordinary Python change reruns a handful of tests in under a second, and a change that affects nothing exits immediately.

**Do not work out the affected set by reading the code instead.** Both intuitive methods were measured against what actually executes, and both are wrong in both directions at once. Editing `shell_argv()` in `sandbox/shell_exec.py` touches 101 tests across six files:

| Method | Files picked | Of the 101 tests |
|---|---|---|
| Name-matched file | `tests/test_shell_exec.py` | 12 |
| grep `tests/` for `shell_exec` | 4 | 12 |
| `scripts/qt` | 6 | 101 |

grep adds nothing over the name match. It picks three files that never exercise the function and misses `test_scheduler.py` (35 tests), `test_heartbeat.py` (26) and `native/test_tools_bash.py` (25) — which are exactly the three consumers `AGENTS.md` documents as depending on this function's `pipefail` semantics, so the tests that would catch a regression are the ones both methods skip. The reason is structural: dependence runs through call chains, not through text, and those files call something that calls `shell_argv` without ever naming it.

It fails the other way too. The same grep picks seven files for `sandbox/git_remote_scrub.py` where one holds every test that exercises the changed function. And the name match assumes a file that often does not exist — of five sampled modules, `usage/render.py` is covered by `tests/test_cli_render_cost.py` and `sandbox/process_group.py` by `tests/test_process_group_kill.py`.

Where a module does have a clean 1:1 test file, the guess is right and `qt` adds nothing. The point is that you cannot tell which case you are in without asking, and `qt` asks.

Four properties are worth knowing. The first three are traps if you invoke testmon by hand; the fourth is a rule for writing tests:

**testmon and `-m` are mutually exclusive.** testmon turns its selection off entirely the moment it sees a marker expression — it says so on a line most people scroll past: `testmon: selection automatically deactivated because -m was used`. This repo's `addopts` always carries one, for the discretionary-tier deselection, so a hand-run `uv run pytest --testmon` quietly runs *everything* while looking like it worked. `qt` clears `addopts` and applies the same deselection through `ISTOTA_DESELECT_TIERS=1`, which `tests/conftest.py` reads. `tests/test_tier_deselection.py` keeps the two sets in step, and fails loudly in the direction that matters — a marker deselected by `addopts` and missing from `DISCRETIONARY_MARKERS` would have an incremental run building Docker images.

**testmon cannot see into a subprocess.** About sixty of this repo's test files drive a shell script, a git binary, a Dockerfile or a rendered template rather than the product's own Python. Measured: changing `scripts/check-private-data.sh` selects **zero** tests, while the 39 tests that exercise that script sit right there. So `qt` does not trust testmon with non-Python changes at all — any changed file that is not `.py` (prose aside) falls back to the full suite. That is the conservative direction, and it is why the fallback is automatic rather than a flag you have to remember.

**An extensionless source file used to abort the whole session.** testmon derives a traced file's extension with `filename.rsplit(".", 1)[1]`, which raises `IndexError` on a name with no dot in it. Three of this repo's Python programs carry no `.py` suffix on purpose — they are on the devbox container's PATH and invoked by name — and `tests/test_devbox_exec_server.py` imports one in-process, so coverage traced it under its real name. The `IndexError` came out of a `pytest_runtest_logreport` hook, which makes it an INTERNALERROR rather than a test failure: every test passed, pytest exited 3, and nothing in the output said which file. The fresh-worktree case above is what made it reliable, since the run that builds `.testmondata` collects the whole suite. `tests/support/testmon_compat.py` patches `SourceTree.get_file` from `tests/conftest.py` to close it. If testmon aborts a session for some other reason, `qt` moves `.testmondata` aside and reruns the suite **without** testmon — the thing that aborted cannot be the thing that answers.

**A test that reads source instead of running it needs help to be seen.** A drift guard asserting against `inspect.getsource(...)` — the shape that proves a deleted copy has not regrown — executes none of the lines it reads, so testmon records no dependency on them. Measured: changing `location_db.connect` selected 26 of `tests/test_location_module.py`'s 39 tests and left out the one test in the file whose whole subject is that function. About a dozen guards of this shape arrived with the duplicate code consolidation, and `qt` could not see any of them (ISSUE-459). They read through `tests/support/drift.py`'s `source_of` now, which records the line range it read against the running test; `drift.install()`, called from `tests/conftest.py`, merges those ranges into the coverage testmon is about to fingerprint, so the guard depends on the block it read — plus the module's own structure block, as any other dependency does. The same change selects 27 tests now. `tests/test_drift_selection.py` measures both directions in a throwaway project, and fails on a raw `inspect.getsource` anywhere under `tests/`. A guard that reads a file's *text* off disk instead — the `rglob("*.py")` sweeps over `src/` — is still invisible and is not covered by this.

`.testmondata` is gitignored and local to one checkout, so **each worktree pays for its own**: the first `scripts/qt` in a fresh one finds no data and runs a full traced suite to build it (~132s against 110s untraced when measured, and proportionally longer now). That is once per worktree, not once per change, and it is the same run you would have done before the first commit anyway — but it means `qt` is not free the first time you reach for it in a new tree. Delete the file to force a rebuild; every `--full` run refreshes it in passing.

Two habits keep it useful. For what a change closes on, follow the Verification section of `AGENTS.md`. And reach for `--par` (or `--full`) when the change is to something central: `db.py` selects ~4,500 tests, which is most of the suite, and serially that is slower than just running everything.

Wrap a full suite run in `scripts/qtest`. Both this suite and vitest size their worker pool from `cpu_count()`, so each run claims the whole machine — correct for one run and pathological for several, which is what happens with work spread across parallel git worktrees. `qtest` is a `flock` semaphore holding one machine-wide slot; it queues the run rather than letting three jobs ask for 36 workers on 12 cores. Every run ends with one verdict line on stderr — `qtest: PASS exit=0 time=3m41s cmd: uv run pytest`, or `FAIL`, or `KILLED-SIGKILL`, or `NO-SLOT` — so a run read through `| tail`, which reports the pipe's exit code rather than the suite's, still says plainly how it went; stdout is left untouched. Exit code 75 means no slot came free and the command did not run, which is not a test failure. A single test file needs no slot, and neither do `ruff`, `svelte-check` or `format:check`.

Four variables tune it: `QTEST_SLOTS` (how many runs may hold the machine at once, default 1), `QTEST_TIMEOUT` (seconds to wait for a slot, default 1800), `QTEST_LOCK_DIR` (default `~/.cache/qtest`, deliberately outside any repo, because the resource being shared is the laptop) and `QTEST_DISABLE=1` to bypass the semaphore entirely.

Nine marker sets are deselected by default (also via `addopts`), each with a different prerequisite, so they are selectable independently:

| Marker | Needs | Runner |
|---|---|---|
| `integration` | a live Nextcloud instance, Garmin credentials, or a running devbox whose exec server answers, from a host shell — see below | `uv run pytest -m integration` |
| `live` | a Claude Code credential (or an API key); costs money — see below | `uv run pytest -m live -n0` |
| `linux` | a real Linux kernel, a usable bubblewrap, and — for the cgroup tests — a delegated cgroup v2 subtree. Docker only when the kernel has to be borrowed from a container | `scripts/test-linux.sh` |
| `image` | a Docker daemon | `uv run pytest -m image -n0` |
| `smoke` | a Docker daemon | `uv run pytest -m smoke -n0` |
| `full` | a Docker daemon, and the network — see below | `uv run pytest -m full -n0` |
| `testbed` | a Docker daemon, and no istota image | `uv run pytest -m testbed -n0` |
| `vm` | `limactl` (Lima 2.x) on an Apple silicon Mac, the network, and tens of minutes on a first run; controls in `scripts/test-vm-negative-control.sh` | `scripts/test-vm.sh` |
| `ml` | the `memory-search` or `whisper` extra | `uv sync --all-extras && uv run pytest -m ml` |

**The `live` marker has three test files.** `tests/live/test_claude_code_append_system_prompt.py` checks that the CLI obeys an instruction carried only by the appended system-prompt file, and fails the run when that file is missing. `tests/live/test_speech_gate_windows.py` runs the speech gate's classifier against fixed room windows and asserts only the verdicts that matter per disposition; a failure there is a reason to read the window and the prompt, not proof of a regression. The evals of the `claude_code` and native brains (tool use, prompt arms, behaviour cases and a replay of a real merge request) are in their own repository, `istota-test-harness`, which runs against an istota checkout inside that checkout's environment; its README says how. **The third, `tests/live/test_claude_code_read_image.py`, is the only thing that can say Claude Code turns a `Read` into sight.** `tests/live/test_claude_code_read_image.py` builds a two-colour PNG with no text, prepares it through the shipped `prepare_image_attachments`, renders the shipped directive with `build_image_prompt`, runs the argv `ClaudeCodeBrain._build_command` produces, and reads the raw `--output-format stream-json` lines for a `Read` call on that path whose tool result carries an image block. Raw lines rather than `brain._events.parse_stream_line`, deliberately: that parser returns `None` for the user frame a tool result arrives in, so a test written against it could only fall back to asserting on the path string istota itself wrote — which a model that opened nothing satisfies. It does not grade the answer's prose; whether the model names the colours is a question about the model. The JSON scanning lives in `tests/live/stream_json.py` and is tested for free in the default suite by `tests/test_live_witness_scan.py`, negative case included, since only the model call needs a credential.

It **skips** rather than fails with no credential, following the `developer.*` checks in `doctor.py`: a witness that hard-fails on every machine without a key is worse than no witness. The probe is `usage.subscription.resolve_token` over the ambient environment, captured at module import because the credential names are on the conftest scrub list. On macOS that probe usually comes back empty even where the CLI is credentialled — the token sits in the login keychain under a per-application ACL — so `ISTOTA_LIVE_TIER=1` asserts that this host can run the tier and turns every skip into a failure, the same split `ISTOTA_LINUX_TIER` draws.

**The devbox half of the `integration` marker needs a running devbox whose exec server answers.** `tests/test_skills_devbox_integration.py` is the only tier that reaches a real container: every other devbox test drives the protocol against a server in a tmpdir on the host, which proves the skill speaks the wire and not that the wire reaches a container. The assertions that make it worth running are the ones only a container can satisfy: a hostname that is not the host's, and a path that exists in the image and nowhere else. Run it from a host shell as `uv run pytest -m integration tests/test_skills_devbox_integration.py -n0 --devbox-user=<user>`. The option selects the per-user socket and promises that the tier must run. Without it, the file skips as an unavailable part of a general integration run. With it, a missing config or an unreachable transport fails the run instead of reporting fourteen skips. A task sandbox cannot run this tier: its config directory is not bound in, so the skill CLI cannot resolve the host-side socket. Command arguments cross the devbox exec transport, but environment variables prefixed onto a shimmed `uv` command do not. The explicit option therefore survives long enough to turn that misuse into a failure. The file used to probe for a Docker-API allowlist refusal and skip on it: the socket a sandboxed task saw was `istota-docker-proxy`, which tracked the exec ids it issued and denied a raw `docker exec` at the exec-inspect step after the command had run, so an envelope reading `ok` or `1` said nothing about the container (ISSUE-313). That proxy is retired, the skill runs `docker` only for `reset`, and the status now comes from `waitpid` over the protocol.

**The cgroup tests need a subtree the driver builds, and it builds one only in container mode.** `sandbox.cgroup.resolve_root()` reads `/proc/self/cgroup` and truncates at the `.service` / `.scope` component; under Docker's default private cgroup namespace that file reads `0::/`, so it answers `None` however writable the tree is, and the `linux`-marked cgroup tests would skip inside the one runner meant to execute them. `scripts/dev/linux-tier-cgroup.sh`, sourced by the driver, remounts `/sys/fs/cgroup` read-write, empties the container's own cgroup into a `supervisor/` leaf (the `DelegateSubgroup=` shape — cgroup v2 will not let one cgroup both hold processes and enable controllers for its children), turns on the controllers, and exports `ISTOTA_TEST_CGROUP_ROOT` only after proving a `memory.max` write succeeds. The tests treat that variable as a promise: set and unusable is a failure, unset is an honest skip. So a Docker without `SYS_ADMIN` or with a read-only cgroup2 mount loses those tests and keeps the rest of the tier.

Native mode never sources that script, and that is the one thing it deliberately does not borrow from the container. In a throwaway container, rearranging the cgroup tree is the point of the file; on a real host it rearranges the machine's own tree, and on a deployment that tree is where the daemon's per-task cgroups live. So a native run leaves `ISTOTA_TEST_CGROUP_ROOT` unset — it also `unset`s an inherited one, since set-and-unusable is the failing case — and the cgroup tests fall through to `sandbox.cgroup.resolve_root()`, which finds a usable subtree only where the run has one of its own and skips otherwise. That fallback is what makes the supported way of getting them work: `systemd-run --user -p Delegate=yes --pty scripts/test-linux.sh`.

A tenth marker, `requires_dac`, is not deselected: it skips itself when the process can bypass permission bits, which is what happens as root inside the Linux runner.

`image`, `smoke`, `full`, `testbed` and `vm` must run with `-n0`. Their fixtures are session-scoped and build one tagged image; N xdist workers would each race to build it, and on the two compose tiers would also bring up their own stacks under one project prefix. `testbed` is on the list for the same reason at a smaller scale — its mail container and two mailboxes are session-scoped, and `vm` because its whole session drives one VM. All five conftests fail the session with that reason rather than letting it happen.

**One shape, with and without a Nextcloud.** `smoke` and `full` are the same fixtures over the same compose file: the shipped `docker/docker-compose.yml` plus `testbed/compose/testbed.yml`, booted through the shipped entrypoint from a `config.toml` the testbed writes. The *lean* shape stops there: the daemon with local storage, plus web and nginx only on a profile that asks for them (`group-memory`, `browser`), seconds to boot, right for a subsystem whose external is an HTTP endpoint. The *full* shape adds `testbed/compose/nextcloud.yml`, a Nextcloud fixture provisioned by `testbed/compose/provision-nc.sh`, and runs istota in full Nextcloud integration against it. Full detail on both, and on everything below, is in `.claude/rules/testbed.md`.

**The full tier needs the network, and it is worth knowing which way that fails.** `provision-nc.sh` runs `app:enable spreed`, `calendar` and `files_external`; only the last is bundled in `nextcloud:30-apache`, and the other two are fetched from the app store at first install. Every `occ` call in that script is `|| true`, so an install with no network writes its provisioning flag and reports success having enabled nothing. `tests/full/test_provisioning.py` asserts outcomes by name for exactly that reason.

## Deployment tiers

Seven discretionary tiers, none of them automatic. Six answer "does the artifact match what the code assumes?" rather than "does the code do the right thing?"; `testbed` is the exception and is described below.

```bash
scripts/test-linux.sh                        # the suite + the linux tests, on a real kernel
uv run pytest -m image -n0                   # the built image's contract
uv run pytest -m smoke -n0                   # end-to-end against the lean compose stack
uv run pytest -m full -n0                    # end-to-end against the full stack, incl. a real Nextcloud
uv run pytest -m testbed -n0                 # wire-level email against a real IMAP/SMTP server
scripts/test-upgrade.sh                      # the current image over an older release's state
scripts/test-vm.sh                           # the stack on a Lima VM provisioned by host/provision.sh
```

**`scripts/test-linux.sh` has two modes, and picks between them.** `ISTOTA_LINUX_TIER_MODE=auto|native|container`, default `auto`. Container mode builds `docker/test/Dockerfile`, binds the checkout read-only at `/src` and runs the suite inside, which is what every macOS developer gets and what the driver did exclusively before. The image installs the dependencies from the lockfile and the project itself as a path entry in `/venv` naming the bind, so `istota` is importable by that interpreter in any child however its environment was built — which is what a deployment gets from `uv sync`, and what neither pytest's `pythonpath` nor a `PYTHONPATH` on the `docker run` could give the tool-server spawn (ISSUE-398). Native mode runs the suite on the host, in the worktree venv, with no Docker at all. `auto` picks native when the host is Linux and bwrap can create both a user and a network namespace here, and container otherwise — so a macOS host lands on exactly the path it always did. `ISTOTA_LINUX_TIER_PRINT_MODE=1` resolves the mode, prints it, and runs nothing.

On a Linux host the container is not merely slower, it tests *less*. Inside it bwrap runs as real root and never creates a user namespace, which is why the container has to be granted `CAP_NET_ADMIN` from outside; the deployment runs bwrap unprivileged, and a host run reproduces that. `--disable-userns` is never exercised in the container either — the flag needs `/proc/sys/user/max_user_namespaces`, which is read-only there, so `_bwrap_supports_disable_userns()` probes false and the flag is dropped from argv, which is why `tests/linux/test_sandbox_real.py` carries a standing instruction that an assertion about nested user namespaces has to guard on that same probe rather than assume the flag is in force. And the `requires_dac` tests skip as uid 0 and run as an ordinary user. What native mode gives up is the pinned toolchain: the image does `uv sync --frozen` and `uv tool install ruff==0.16.4` where a host run gets the worktree venv, though `tests/test_lean_install.py` pins the dev-group ruff equal to the image's so the lint gate still matches. The host needs `bubblewrap git sqlite3 procps` present, which the image installs.

**`auto` never picks native on a host running the deployment.** Unsandboxed and correct is not the same as safe: the native tier spawns real bwrap namespaces and claims every core through `-n auto`, on the machine the daemon is running on. The driver probes rather than trusting whoever typed the command, and refuses with **exit 75**, naming both ways on: `ISTOTA_LINUX_TIER_MODE=container` to build and run the image there instead, or `ISTOTA_LINUX_TIER_MODE=native` to mean it. Neither is reachable by forgetting, which is the point.

Three arms, because no one of them sees every install shape and the dangerous answer is the false negative. **The units cannot be named in advance**: the old bare-metal role named its units `<namespace>-scheduler.service` and the same for `-web`, `-webhooks`, `-devbox-proxy@`, `-docker-proxy@` and `-devbox-iptables`, with the namespace an inventory variable. A host still running such an install is exactly the host this guard exists for, so the probe enumerates active units under both the system and the user manager and matches on those suffixes, rather than asking `is-active istota-scheduler.service` by name. **The config is not at one known path either**, so what it checks is the two absolute-or-HOME-relative paths from `config.py`'s search order: `/etc/istota/config.toml` and `~/.config/istota/config.toml` (under `$XDG_CONFIG_HOME` when that is set), the latter being where the removed standalone install kept its config, with no unit at all. The third arm is `docker ps`, for the stack, whose config is on the VM's config directory and whose daemon runs in a container. `ISTOTA_LINUX_TIER_DEPLOYMENT_CONFIG` adds a fourth path and can only make the guard stricter; it never replaces the list, because a variable that switched a safety guard off would be one `export` away from the thing being guarded against.

**`testbed` is the odd one and is worth one paragraph.** It builds no istota image and brings up no stack: it runs a small mail server in a container and calls `poll_emails` and the email skill directly against it, over a local SQLite database. So it is not an artifact tier — it is the only place in the tree that opens a socket to a real IMAP or SMTP server, which is what inbound email routing, thread matching and the untrusted-sender gate have repeatedly needed and never had. It is deselected because it needs Docker, and it needs `-n0` because the mail container and its two mailboxes are session-scoped.

**Every one of them needs a Docker daemon that will create and start containers — the Linux tier unless it runs natively — so a sandboxed agent task cannot run any of them.** A task reaches Docker not at all: no socket is bound into a sandbox at any path and no `DOCKER_HOST` is exported, so the `docker` binary a task can still resolve under the read-only `/usr` bind fails at connect. The allowlist proxy that used to permit inspect, archive, restart and exec against the task's own container — and nothing that creates or starts one — is retired along with its bind. The Linux tier's container mode additionally wants `CAP_SYS_ADMIN`, `CAP_NET_ADMIN` and unconfined seccomp, which is the exact capability the sandbox exists to deny. This is structural, not a misconfiguration: widening the allowlist to admit it would hand every task a host escape. Both shell drivers refuse up front with **exit 75** — the tier did not run, which is a different thing from the tier running and going red.

The two shell drivers refuse up front when `ISTOTA_SANDBOXED` is set, and say so rather than failing later. The refusal still earns its place now that no socket is bound at all: a `docker version` or `docker info` precheck fails at connect, which is a message about a socket rather than about the boundary, and a driver that got past one would die minutes later inside `docker build` reporting a buildx error that describes nothing at all. The refusal is what names the real reason. It predates the socket's removal, when `docker version` was on the allowlist and a task passed that precheck outright.

**For the Linux tier, Docker is not the whole reason and on a Linux deployment host it is not the one that bites first.** A task's own sandbox passes `--unshare-user --disable-userns` wherever bwrap supports the flag (`executor.py`, `_bwrap_supports_disable_userns`), and that switches off exactly the nested user namespace a second bwrap needs to start. So on the production shape both routes are shut: the container cannot be created, and bwrap cannot be run directly either. That matters because native mode makes "skip the container" a supported flag — an agent reading a refusal phrased only in terms of Docker, on a machine that is already Linux with `/usr/bin/bwrap` in view, has an obvious next move that fails with a namespace error naming nothing about the real boundary. No value of `ISTOTA_LINUX_TIER_MODE` opens either route.

The driver **probes** rather than asserting that second half, and the distinction is worth keeping: a deployment on bwrap older than 0.8 never got `--disable-userns` at all, so a nested namespace really would start there, and the refusal says so instead of claiming a boundary that is not present. It still refuses — a task runs on the machine the daemon runs on, and the sandbox masks the database directories, keeps config out of view and routes the network through an allowlist, so the suite would go red on the sandbox rather than tell you anything about it — but it refuses for the reasons that are true.

That refusal **exits 75**, the same code `scripts/qtest` uses for "the command did not run". Every real failure in those scripts exits 1, so the two are distinguishable from the status alone: 75 means the tier was out of reach and nothing was tested, and it is not a red suite.

**What an agent should do instead.** When a change touches the sandbox, the network proxy, the skill proxy, a migration or the image, say in the merge request that it does, name the tier that covers it, and ask for the run before merge. That is a complete handover, not an apology: the reviewer knows which command to run and why. Do not merge a sandbox-touching change while quietly reporting the default suite as green — that suite patches `_bwrap_available` and checks argv, so it has never executed the code path in question.

The tier that executes it is `smoke`. `tests/smoke/test_sandbox_in_stack.py::TestTheDatabaseMasks` reads `db_path.parent` from inside a live task in the shipped image and requires an empty read-only tmpfs there, which tells a sandbox that ran from one that was skipped — a Bash tool call whose output came back proves neither. It found the deployment running every task unsandboxed the first time it was run. `tests/smoke/test_sandbox_repos_isolation.py` is the second witness of that kind: it seeds another user's subtree under `developer.repos_dir` on the host and requires the path to be missing from inside the task, so a skipped sandbox — where the daemon's own view is what the task gets — fails it rather than passing quietly. `TestTheComposedSystemPromptInTheStack` is the third: it reads `system_prompt.txt` out of the task's control directory from inside a live task and requires it to hold Istota's standing instructions, to refuse an append, to refuse a file planted anywhere in that directory, and a sibling file in the *per-user temp directory* — a different directory — to stay writable, which is what separates a read-only bind scoped to the control directory from a task directory that went read-only wholesale. Two further answers require a neighbouring task's control directory to be absent and unreadable, which is what witnesses that the bind is scoped to this task rather than to the per-user level above it.

When to run each:

| Tier | Run it when | Cost |
|---|---|---|
| `scripts/test-linux.sh` | you touched the sandbox, the network proxy, the skill proxy, per-task cgroups, or anything else whose behaviour differs on Linux | minutes; the whole suite, in a container on macOS and on the host itself on Linux |
| `-m image` | you touched either Dockerfile, the entrypoint or `istota setup`, or anything about where a binary lives; and before a release | under a minute against a warm layer cache; builds both images natively |
| `-m image --platform amd64` | on an amd64 host, when you need the deployment architecture itself; not on a Mac, where it takes over an hour under emulation and the sandbox tests fail because bwrap cannot start | a plain `-m image` before a release covers the same assertions natively, including the devbox image's |
| `-m smoke` | you touched the developer skill's forge chain, the sandbox, the entrypoint, the compose stack, ntfy, feeds, or outbound email | a few minutes against a warm layer cache: one stack per profile rather than per test, so most of it is one boot for each profile the run touches |
| `-m full` | you touched `entrypoint.sh`, `provision-nc.sh`, `docker-compose.yml`, Talk, Nextcloud storage or shares, or anything about first-boot provisioning; and before a release | minutes, most of it one cold boot of six containers — 50 to 84 seconds to both healthchecks on warm base images, then the scenarios |
| `-m testbed` | you touched inbound email — routing, threading, the confirmation gate, the DMARC canary — or anything in `skills/email/` | about half a minute, one small container |
| `scripts/test-vm.sh` | you touched `host/`, `ansible/`, the compose run contract, ingress, the rclone mount or the devbox egress rules | tens of minutes on a first run, then minutes; one Lima VM kept between sessions |
| `scripts/test-upgrade.sh` | you touched a migration, a config key, or `config.toml` generation | seconds against a cached capture |
| `scripts/test-upgrade.sh --from-floor --shape volume` | before a release | seconds, plus one container the first time |

The costs above were measured on one arm64 developer machine with warm caches; they are the shape of each tier rather than a threshold.

A run removes the images it built when it ends (`testbed/images.py` records each build, `tests/conftest.py` removes them), and drops build cache unused for 48 hours. An image named by `ISTOTA_IMAGE_TAG` was not built by the run and stays. Set `ISTOTA_KEEP_TEST_IMAGES=1` to keep what a run built, for example to reach for an image by hand afterwards.

Three of these carry a negative control, and the controls are not a formality — on a tier that asserts against an artifact, reading the test tells you almost nothing about whether it can fail. `scripts/test-image-negative-control.sh` covers both halves of the image tier and requires each to go red against a deliberately broken image.

The istota half is one control: the image with `/usr/local/lib/istota_forge` removed. The devbox half needs **eleven**, because that file asserts several separable things and no single broken image reaches all of its assertions:

| Control | Turns red | Why it is separate |
|---|---|---|
| `Dockerfile.devbox-no-forge` | the six forge version assertions | removing the directory leaves `/usr/local/bin/gh` alone — it is a *copy* of the wrapper, not a symlink — so four assertions stay green |
| `Dockerfile.devbox-stale-wrapper` | the byte-identity assertion | the file is present and still runs; only its bytes differ. Deleting it makes that test raise before it compares anything, which proves the file exists rather than that the comparison works |
| `Dockerfile.devbox-real-binary-on-path` | `test_what_resolves_is_the_python_wrapper_not_a_real_binary` | the bypass reached by overwriting the wrapper on PATH |
| `Dockerfile.devbox-forge-dir-on-path` | `test_the_name_resolves_to_the_wrapper`, `test_the_real_binary_is_off_path` | the same bypass reached by the likelier route — one `PATH` entry, no file changed. The other three controls left these four assertions either untouched or failing through a guard rather than through their own comparison |
| a real build with `--build-arg DEV_UID=1234` | `test_the_dev_account_has_the_default_uid_and_gid` | the only control that is a build rather than a perturbation. `DEV_UID` exists so a build can pass the daemon's own uid, and the only way to know the arg works is to use it — `usermod -u` on the built image would turn the same assertion red and prove nothing about `ARG DEV_UID`. It is also the only one that has to pass `--platform` itself, since it starts from a multi-arch base rather than from the built image |
| `Dockerfile.devbox-home-owned-by-a-stranger` | `test_the_home_directory_belongs_to_the_dev_account` | that test compares two of the image's own self-reports, which is the shape of an assertion that agrees with itself on any image. The build-arg control moves the account and the directory together and leaves it green, which is correct and is why both exist |
| `Dockerfile.devbox-stale-exec-protocol` | the exec protocol's byte-identity assertion | the second file `scripts/sync-devbox-lib.sh` syncs. Same argument as `devbox-stale-wrapper`: present, importable, different bytes |
| `Dockerfile.devbox-no-exec-server` | `test_the_exec_server_is_installed_and_executable`, and both transport-startup assertions | the supervisor is intact and loops on exit 127, so nothing ever binds. It also turns the `/home/dev` repair test red, for the wrong reason — that test probes the wire — which is why it is not named there |
| `Dockerfile.devbox-no-home-repair` | `test_the_supervisor_repairs_a_home_directory_with_the_wrong_owner` | the transport comes up normally and only the repair call is removed, so the assertion reaches its own comparison. The `sed` verifies its own edit took, because a control that quietly changed nothing reports a green tier as proof |
| `Dockerfile.devbox-restart-respawns` | `test_a_restart_request_stops_the_supervisor` | the supervisor's half of `devbox reset`: the server still answers and exits with the restart status, and only the supervisor's reading of that status is broken, so it respawns the server instead of stopping the container |
| `Dockerfile.devbox-workspace-present` | `test_the_image_has_no_workspace_directory` | an absence assertion is the archetype of a test that can never fail: `test ! -e` against a path nothing creates passes on any image at all |

Six assertions in that file have no control, deliberately, and each fails closed rather than passing vacuously: `test -x` against a named absolute path, `python3 -c 'import …'` against a named directory, a `Cmd` compared to an exact list, `command -v uv` compared to the directory the home volume mounts over, the graceful-stop assertion (a log line only a graceful shutdown writes, plus an unlinked socket), and the unconfigured hold (a process still alive and a message naming two literal variables).

The script takes a mode to run one half or one witness instead of everything: `devbox`, `run-contract`, `secrets`, `rendered-config`, `web-setup`, `document-render`, `group-rooms`, `cli-harness`, `cli-witness`, `browser-console`, `browser-uid`, `plugins` and `tls-groups`. Its header says what each one breaks; the ones with more to say are below.

**Each control names the exact parametrized node ids it must turn red**, and the script requires those to appear in pytest's own `FAILED` summary. Checking only the exit status is not enough, and that is not hypothetical: the first cut did that, and one control passed on a `UnicodeDecodeError` raised inside `subprocess` before its assertion ever ran — red for the right image, for the wrong reason, which is indistinguishable from a working assertion and is exactly what a control exists to tell apart. The underlying harness bug is fixed too (`errors="replace"` in `tests/image/conftest.py`).

The first-run setup server has its own control, `scripts/test-image-negative-control.sh web-setup`. It builds `docker/test/Dockerfile.setup-any-code` on top of the built istota image: the same image with the setup code comparison in `webui/setup_app.py` replaced by `if False:`, so the server takes any code. Against it, `tests/image/test_web_setup.py::TestTheSetupCode::test_a_wrong_code_is_refused` and `tests/image/test_web_setup.py::TestTheSetupCode::test_the_right_code_unlocks_with_a_strict_secure_cookie` go red (the wrong code unlocks and spends the code, so the right one is then refused), and the other 13 tests in the file stay green. The script requires the first of the two in pytest's `FAILED` summary and requires `TestFinish::test_finish_answers_and_the_server_exits_0` not to fail, which shows the red came from the code check rather than from a server that never started. It needs the istota image built by `uv run pytest -m image -n0 tests/image/test_web_setup.py` first.

The admin browser console's socket has its own control, `scripts/test-image-negative-control.sh browser-console`. It builds `docker/test/Dockerfile.browser-no-console-socket` on top of the built browser image: the same image with x11vnc's `-unixsock` argument removed from `pool.py`, so the instance starts and the console directory exists but no socket appears. Against it, `tests/image/test_browser_image.py::test_the_web_uid_reads_x11vnc_through_the_console_socket` goes red on the banner (`'connect': 'FileNotFoundError'`), and the script refuses a red that came from an instance that never started. It needs the browser image built by running that test first.

The public listener's key exchange has its own control, `scripts/test-image-negative-control.sh tls-groups`. It copies `docker/nginx/tls.conf` with `ssl_ecdh_curve X25519;` in place of the pinned groups and binds the copy over the shipped one through `ISTOTA_TEST_NGINX_TLS_CONF`. Against it, `tests/image/test_nginx_ingress.py::test_the_key_exchange_groups_are_pinned`, `test_a_client_offering_only_the_hybrid_group_is_served_with_it` and `test_a_default_client_negotiates_the_hybrid_group` go red, and the script requires the X25519 client to stay green, which shows nginx started and the handshake probe ran. The same mode then runs `tests/image/test_istota_image.py::TestGroupBTheRuntime::test_the_ssl_module_is_openssl_3_5_or_later` against `python:3.12-slim-bookworm` (OpenSSL 3.0, pinned by digest in the script) through `ISTOTA_IMAGE_TAG`, and requires it red on `(3, 0) >= (3, 5)`. Neither half needs the istota image built.

What Chrome's user can reach has its own control, `scripts/test-image-negative-control.sh browser-uid`. It builds `docker/test/Dockerfile.browser-uid-unhardened` on the native browser image, with Chrome's sandbox, the API's closure to its own uid, websockify's drop and the root-owned `/app` taken back. A test per closure in `tests/image/test_browser_image.py` goes red on its own read, and the script refuses the run if the probe's read of a stand-in failed too, since that would mean the probe broke. The vm tier's `browser-uid-unhardened` does the same on the VM's real AppArmor and 0400 secret.

Skill plugins have a witness on three tiers. `tests/image/test_plugins.py` runs the exact one-shot `istota-stack plugins sync` uses against the built image, read-only and with no network, and requires the synced tree to load: `istota-skill skills list` shows the fixture plugin with `origin: "plugin"`, and doctor lists it. It also requires the tree to be on no interpreter's path: no `.pth` in the virtual environment names it, and a plain interpreter, which is what the web process is, cannot import the plugin's package (#1257). Its control, `scripts/test-image-negative-control.sh plugins`, builds `docker/test/Dockerfile.plugins-pth`, the image with the old `.pth` line put back. It requires `TestTheImage::test_no_pth_names_the_plugins_tree` and `TestTheSyncedTreeLoads::test_a_plain_interpreter_cannot_import_the_plugin` red, and every `TestTheSyncOneShot` test and `test_skills_list_shows_the_plugin` green, so the red comes from the path and not from a tree that was never built or a plugin that never loaded; it needs the istota image built by the tier first. `tests/vm/test_plugins.py` drives `istota-stack plugins sync` on the provisioned VM: exit 2 and a restart on a change, `unchanged` on a second run, and the skill gone after its wheel is removed. `tests/smoke/test_plugin_in_stack.py` runs on the `plugins` profile, a lean stack with the plugins overlay and a tree built before boot, and runs the plugin's CLI from a task through the real sandbox and proxy: the CLI gets no private credential descriptor, and `/app/plugins` does not exist inside the sandbox. The fixture plugin and its wheel come from `tests/support/plugin_fixture.py`.

The upgrade tier's control is the forge-less istota image passed through `ISTOTA_IMAGE_TAG`:

```bash
ISTOTA_IMAGE_TAG=istota-test/no-forge:control uv run pytest -m image -n0 tests/image/test_upgrade.py
```

A clean run there is the failure. Build that image yourself first, or run the control script with `ISTOTA_KEEP_TEST_IMAGES=1`, since the script removes what it built.

The group-owned-rooms witness in that file (`TestGroupOwnedRoomsUpgrade`, #816) has its own two controls, `scripts/test-image-negative-control.sh group-rooms`. `Dockerfile.group-rooms-converted` makes the migration convert every linked room to group-owned, which must turn `test_no_linked_room_is_converted` red; `Dockerfile.group-rooms-drifted` adds `rooms.membership_source` as a nullable column, unlike `schema.sql`'s, which must turn `test_an_upgraded_database_matches_a_fresh_one` red. Each requires the other test green. The oracle there is `schema.sql` applied to an empty file, not a fresh database: `db._run_migrations` creates `rooms` before `schema.sql` runs, so a fresh database takes the migration's column definition too and agrees with a drifted one.

The CLI credential witness, `tests/smoke/test_cli_credential_unreachable.py`, has its own control, `scripts/test-image-negative-control.sh cli-witness`. The witness runs a `claude_code` task in the shipped image with a fake `claude` that sends shell probes as tool calls through the tool harness, and asserts that no probe finds the CLI's credential (the environment, every readable `/proc/*/environ`, the credentials file) and that a CONNECT to `api.anthropic.com:443` is refused, in both auth modes. The control sets `ISTOTA_CLI_WITNESS_CONTROL=cli-runs-tools`, which makes the fake run the probes in its own unwrapped process, where the credential is, as the CLI's own Bash did before the harness. The script requires the environment, process, result and connect tests red in both modes, and the probes-ran test green, so the red comes from the credential being found rather than from a probe that never ran. The credentials-file test stays green under the control, because the harness CLI's `HOME` is empty and its file is under `CLAUDE_CONFIG_DIR`.

The same file covers the three direct callers on the harness, health OCR, the code reviewer and doctor's model probe, through their own entry points. Doctor grants Bash and gets the shell probes. OCR and the reviewer grant no Bash, so their probes are `Read` calls on the daemon's credentials file, the harness's link to it and `/proc/<cli pid>/environ`, which must each come back as the roots' refusal, and a Bash call that must not run. The connect test does not apply: a direct caller has no CONNECT proxy and no `--unshare-net`, so its tool server shares the daemon's network namespace, and the file asserts that for all three callers. The task class asserts the opposite with the same comparison, which is the half the control turns red. The same control turns the direct callers' result, process-environment, credentials-file and Bash tests red and requires their caller-ran test green. Doctor's credentials-file test under `api_key` stays green, since there is no file to find. Those `Read` calls stop at the roots, so a third class runs the shell probes in `build_daemon_sandbox`'s wrap directly, as OCR and the reviewer each call it, with the credential in the environment of the driver above it and planted in the default harness root. The control runs them unwrapped.

`cli-witness` then runs a second control, `docker/test/Dockerfile.cli-env-not-stripped`, an image with `without_claude_runtime_env` replaced by a copy. A direct caller's `BrainRequest.env` is `build_model_cli_env`, which holds the credential, so that strip is what keeps it from the tool server. The control requires doctor's result and process-environment tests red and OCR's and the reviewer's green, read from `PASSED` lines, since a test that never ran has no `FAILED` line either.

A third control, `docker/test/Dockerfile.daemon-sandbox-no-wrap`, makes `build_daemon_sandbox`'s wrap return its command unchanged. OCR's and the reviewer's roots refuse the same either way, so what sees it is `test_the_running_tool_server_is_in_a_namespace`: the fake reads `/proc/<pid>/ns/{mnt,net}` for each tool server process from outside, leaving out bwrap's first process, which stays in the CLI's mount namespace. The control requires that test red for OCR and the reviewer on its mount comparison, and their refusal tests and all of the doctor's tests green. No control reaches the same test's network comparison, since an unwrapped server is in the CLI's network namespace too. It runs the direct callers' class alone, because the namespace class calls the same wrap directly and goes red by construction. Docker Desktop has no AppArmor, so reading those links under the shipped profile was checked by hand on the test VM, in enforce mode; no vm-tier test holds it.

`host/istota-stack` has its controls in `scripts/test-stack-negative-control.sh`. Each breaks one property in a copy of the script and hands the copy to the default suite's `tests/test_istota_stack.py` through `ISTOTA_STACK_SCRIPT`, so most of them need neither Docker nor a VM. With no argument it runs the two release-integrity controls, `skip-verify` and `user-keyring`. `bundle-skip-verify` and `images-skip-signature` break the checks on `update --bundle` and `update --images`, the Mac app's offline update path. `rotation` runs the three release key rotation controls, each required to turn exactly its named tests red: `rotation-without-to-signature` drops the check of the incoming key's signature (red: `test_a_to_signature_by_another_key` in `tests/test_release_key_rotation.py`), `rotation-adopted-before-tag-verifies` adopts the new key before the tag is checked against it (red: the sequence-gap, third-key and old-key-tag refusals in the same file), and `rollback-without-object-pin` makes `rollback` ignore the recorded tag object (red: `TestRollback`'s rollback across a rotation and its moved-ref refusal). `setup-web` runs five controls for `istota-stack setup --web`, and each must turn exactly its named node ids red, with every other test in the setup classes green:

| Control | Breaks | Turns red |
|---|---|---|
| `setup-unmarked` | installs staging without checking the `setup-done` marker | the five `TestSetupWebUnfinished` tests and `TestSetupWebFinished::test_a_linked_marker_is_not_a_finished_setup`, plus the four re-run tests that end without the marker (`TestSetupWebRerun`'s no-marker, failed-restore and failed-start tests, and the cancel test) |
| `setup-mint-in-staging` | mints the code, certificate and key into staging instead of root's own `.setup/`, then copies them back, so only the staged files' mode is wrong | `TestSetupWebMints::test_the_code_and_certificate_are_root_s_and_the_copies_read_only` |
| `setup-no-lock` | skips the setup lock, so `setup-code` says no setup is running (a second run is still refused, by the stack lock) | `TestSetupCode::test_during_a_setup_it_prints_the_instructions` |
| `setup-no-restore` | starts the stack after an abandoned `--force` re-run without putting the snapshot back | `TestSetupWebRerun`'s no-marker, signal and failed-restore tests, and `TestSetupCancel::test_a_cancel_during_a_re_run_puts_the_previous_setup_back` |
| `setup-server-in-foreground` | runs the setup server in the foreground, so a signal waits for the server to exit | the two signal tests, in `TestSetupWebRerun` and `TestSetupWebFirstRunSignal` |

`mac-purge` runs nine controls for the Mac script's `destroy --purge` the same way, handing a broken copy of `host/mac/istota-stack` to `tests/test_mac_istota_stack.py` through `ISTOTA_MAC_STACK_SCRIPT`, each required to turn exactly its named `TestDestroyPurge` tests red. Each also runs alone by its own name. The first two:

| Control | Breaks | Turns red |
|---|---|---|
| `mac-purge-unmarked` | deletes the recorded folder without checking for `.istota-workspace` | `test_a_folder_without_the_marker_is_kept`, `test_a_kept_folder_keeps_the_key_its_backups_need` |
| `mac-purge-default-folder` | takes the folder from `workspace_or_default`, so an instance with no state of its own deletes `~/Istota` | `test_an_instance_with_no_recorded_folder_deletes_no_folder` |

The other seven (`mac-purge-app-state`, `-cli-state`, `-cli-lima`, `-legacy-state`, `-own-lima-folder`, `-own-lima-key`, `-lima-key`) cover the other places an install can record the same folder or Keychain item: the Mac app's state directory, the command-line install's state seen from the app, another Lima instance's `lima.yaml`, and the old state location. The two `own-lima` controls break the opposite way, counting the VM being purged as another owner of its own folder or key, so that a real purge deletes nothing.

`no-drop` and `rollback` run against the image tier and need Docker.

### Which shape a subsystem belongs on

The rule is not real-versus-stubbed. It is what the subsystem needs in order to be exercised honestly, and cost breaks ties.

| Subsystem | Shape | Why |
|---|---|---|
| Forge chain | lean | The forge is HTTP and git over HTTP. A stub is the real protocol; a real GitLab is a heavy container for no added fidelity |
| ntfy | lean | A POST with headers. The assertion is about bytes on the wire, which a stub records better than a real server |
| Feeds | lean | Static documents over HTTP, plus conditional-GET behaviour a stub can drive deliberately |
| Sandbox masks, secret isolation | lean | Cheapest place to run them. Both shapes carry the same concessions, so this is a cost choice rather than a constraint — and `tests/full/test_provisioning.py` repeats the mask assertion, since the full shape's two `security_opt` lines are otherwise checked only by parsing a compose file |
| Email, wire level | neither | A mail server standalone, no istota container at all. That is the `testbed` marker |
| Email, deployed path | lean | `poll_emails` needs no Nextcloud for attachment-free mail |
| Email notes, drafts and thread rooms in the web app | full | A private room is user-created, and only the full shape runs the web app to create one through |
| Email attachments | full | The write lands under `/mnt/shared` on both shapes; only the full one can read the bytes back out of Nextcloud |
| Talk, storage, shares, notifications | full | The client negotiates capabilities. A stub that answers that wrongly is worse than no test |
| Provisioning and first boot | full | The thing under test *is* `entrypoint.sh` and `provision-nc.sh` |

Fifteen profiles carry that split, all listed in `testbed/profiles.py`'s `ALL`. A profile is a named shape plus the services it runs plus any extra config, declared per test as `@pytest.mark.profile("forge")` and defaulting to `base`; `StackPool` keys by name and boots each one once per session.

| Profile | Shape | Services |
|---|---|---|
| `base` | lean | model |
| `group-memory` | lean | model, with web and nginx started |
| `forge` | lean | model, gitlab, with the network sandbox off (the forge stub speaks plain HTTP) |
| `no-forge` | lean | model, gitlab, on an image with the forge binaries removed |
| `network` | lean | model, gitlab, tls, with the network sandbox on: the run contract's network witness |
| `notify` | lean | model, ntfy |
| `feeds` | lean | model, feeds |
| `mail` | lean | model, mail |
| `signaling` | lean | model, signaling |
| `browser` | lean | model, signaling, plus the shipped `browser` service, web and nginx |
| `public-job` | lean | model, with `browser.enabled` set and no browser container |
| `plugins` | lean | model, with the plugins overlay and a plugin tree built before boot |
| `email` | lean | model, mail, ntfy, with `confirm_sender_match = "verify"` |
| `email-hold-all` | lean | model, mail, ntfy, as `email` with the outbound approval floor at `all` |
| `full` | full | model, nextcloud, mail, signaling, ntfy |

Fine-grained on the lean shape, exactly one on the full shape. Many profiles is an argument about a thirty-second boot — a stack with every subsystem on has the daemon polling mail, feeds and Talk during every unrelated test — and it inverts at a cold six-container one, where a second full profile would be a second cold boot to run one more scenario. A test that needs a stack nobody else has touched declares `@pytest.mark.profile("full", fresh=True)` and pays for a private one.

### What the full shape concedes

`testbed/compose/testbed.yml` is a harness concession file, not a deployment recipe. It is the complete list of ways a stack either tier boots differs from the stack an operator boots, each entry carrying its reason inline. Read it before adding to it, and add there rather than assembling a fragment in Python, so a new concession gets reviewed:

- One image tag per checkout on every service built from the istota Dockerfile, built on the session's first boot and run as a tag after, which is also how a negative control's prebuilt image is run.
- `extra_hosts: host.docker.internal:host-gateway`, so a host-side stub is reachable by one name on Docker Desktop and Docker Engine alike.
- The config directory the testbed wrote, bound read-only at `/data/config`, where `istota setup` would have written it.
- `/mnt/shared` replaced by an empty volume, because the shipped bind's `rslave` is refused on Docker Desktop for a macOS path. The full shape's `nextcloud.yml` replaces it again with the fixture's shared volume.
- The shipped `tasks` healthcheck, polled faster, since a test waits on it at every boot.
- `ISTOTA_WEB_INSECURE_COOKIES=1` on `web`: the tiers sign in with httpx over plain http, and its cookie jar sends a `Secure` cookie back over https only.
- The browser's fixed `container_name` reset, so two stacks on one machine can each run one.
- Both networks on small subnets from `172.16.0.0/16`, picked per stack, because a default Docker daemon's address pools run out at about fifteen stacks.

Per-session values are in the env-file the pool writes, because a file in the repository cannot hold a value invented at boot: the image tag, the config and secrets directories, the published ports, the two subnets, and on the full shape the generated passwords, the OAuth2 pair and the reserved `NC_PORT` with its matching `ISTOTA_WEB_CALLBACK_URL`. Which modules a full profile runs is written into the config the testbed generates.

**The sandbox grant is the shipped file's.** The `daemon` service in `docker/docker-compose.yml` carries the run contract: the shipped seccomp and AppArmor profiles, `systempaths=unconfined`, `no-new-privileges`, `cap_drop: ALL` with six root-phase capabilities, a read-only root and a private cgroup namespace. The container's root phase delegates its own cgroup and drops to uid 10001 before the daemon starts. No test overlay may touch those lines; `tests/test_container_security_profiles.py` holds that. `tests/smoke/test_run_contract.py` witnesses the contract in a running stack, and `scripts/test-image-negative-control.sh run-contract` proves each witness can fail.

### The storage backend

`Config.storage_is_nextcloud` is a Nextcloud URL together with `workspace_mount_path` (a URL alone is a Nextcloud install with a local workspace), and both values are shipped storage modes of the one deployment: `local` is what the stack runs with no Nextcloud, not a test convenience. So a change that decouples istota from Nextcloud and breaks the Nextcloud-free install has to go red somewhere.

Both modes are booted. The testbed writes the config `istota setup` writes for each: every lean profile runs local storage, with `workspace_path` at `/data/workspace` in the stack's state, and the full profile runs full Nextcloud integration, with `workspace_path` and `workspace_mount_path` at `/mnt/shared`. `storage.py` branches on `has_workspace` rather than on the backend, so briefings, memory and the tasks file take the identical path under both.

Three things differ, each a pure function of a `Config`, so they are also held without a stack: the prompt's file-tool vocabulary and the skill menu (`available_capabilities()` drops `nextcloud` on an empty URL), both prompt content held by the goldens as the `base_nextcloud` / `base_local` pair, and the `runtime.mount_liveness` doctor check, `ok` under `nextcloud` and `skip` under `local` (`tests/test_doctor.py::TestMountLiveness`). Whether a setup with no Nextcloud writes a config that loads as `local`, with the workspace at `/data/workspace`, is in `tests/test_setup_container.py`.

Because every lean profile runs local storage, `runtime.mount_liveness` reports `skip` there, and a `doctor` assertion in this tier names the checks it cares about instead of comparing a whole payload. Keep the lean shape free of Nextcloud: adding a Nextcloud stub to it for an unrelated reason would silently delete the only booted local-storage coverage.

### Shared machinery, and how to add a tier

The pieces under `testbed/` are general, not forge-specific. The forge chain is the first thing to use them, and it should not be the last:

- `stack.py` — bringing a compose stack up and down, waiting for a service to report healthy, sweeping leftovers from an interrupted run (a project whose owning pid is still alive is left alone), and `Stack`, which is what a scenario is handed: `submit`, `script`, `exec`, `doctor`, `restart`, `logs`, `diagnostics`.
- `probe.py` — reading the framework database of a stack that is currently running, or of a local file.
- `httpstub.py` and `services/` — the `Service` protocol every external the daemon talks to conforms to, and the shared `ThreadingHTTPServer` base under the ones we wrote. `services/model_endpoint.py` is a deterministic model endpoint serving canned turns over HTTP, so a task's path through the daemon is reproducible without an LLM; `services/gitlab.py` answers enough REST v4 for `glab` plus a real git over HTTP.
- `profiles.py` — what a scenario declares it needs: a shape, a set of services, and any extra config.

`tests/support/upgrade.py` — capturing an older release's `config.toml` and schema — deliberately stayed where it is. It belongs to the upgrade tier, and `scripts/test-upgrade.sh` reaches it by string path.

`testbed/` sits beside `src/` rather than inside `tests/` because it is not part of the shipped application and two repos outside this one (istota-demo, istota-redteam) are meant to consume it. They do not yet; each still carries its own copy. It has its own `pyproject.toml` and imports no pytest, so a failure surfaces as a raised `StackError` rather than as a call into a test runner that is not installed. When a new subsystem needs an end-to-end tier, write a service and reuse these — don't build a second stack alongside them.

`testbed/services/model_endpoint.py`'s wire formats have their own tests in the default suite (`tests/test_model_endpoint.py`): the OpenAI half pinned against the real provider over a real socket, and the Anthropic Messages half, which the `claude` CLI speaks, pinned by event shape since no Anthropic client is installed for tests. That matters more than it looks: nothing in a smoke test can tell a correctly framed stream from a subtly wrong one — a stream missing its completion signal arrives as a task that failed for a reason unrelated to what the test was asserting.

### Writing a new service

A **service** is anything the daemon talks to that is not the daemon, real or written by us; a **stub** is one we wrote. The protocol in `testbed/services/__init__.py` has five required members: `name` (its registry key), `container_url` (the address a process inside the container reaches it on, which the caller never has to know the shape of), `config()`, `reset()` and `close()`.

Four more are optional and resolved by `getattr`, so a service implements only the ones it needs:

| Member | Implemented by | What it is for |
|---|---|---|
| `compose_env()` | `mail`, `signaling` | Host paths and image tags a compose *overlay* binds, and container secrets a shipped service is declared from. Distinct from `config()`: none of these reaches istota's own config |
| `container_state_paths` | `gitlab` | Container-side directories this service's use dirties. They are `rm -rf`'d as root inside the container, so the list is validated against a protected-path set that refuses `..`, relative paths and anything at or under the database and config directories |
| `bind_stack(stack)` | `nextcloud`, `mail` | Hands the service the stack it belongs to. It is what lets an attached service exist at all |
| `describe()` | most | What the service renders about itself into `Stack.diagnostics` |

The checklist for adding one: register the factory in `REGISTRY`, give it a branch in `services.build()` (a deliberately non-uniform adapter — `tests/test_testbed_services.py::test_it_covers_every_registered_service` fails without it), list the name in `HOST_STUBS` or `ATTACHED`, give it a profile in `testbed/profiles.py` with an entry in `profiles.ALL`, and — if it ships a new module — add it to `only-include` in `testbed/pyproject.toml`. That last one fails quietly: the in-tree import keeps working and only an installed consumer sees the gap.

Keep the dependency footprint to the standard library. `testbed/` depends on `cryptography` and nothing else on purpose, because a resolver conflict would push the two rigs outside this repo back to copying the package rather than installing it.

Call recording is deliberately not on the protocol. It is on `HttpStub`, the shared `ThreadingHTTPServer` base, because it does not generalize — a mail server speaks IMAP and Nextcloud is asserted through its own API. A `calls` list on the protocol would mean something different for the real servers among the services.

Four rules bind anything added. The first three are enforced in the default suite rather than left as convention — `tests/test_testbed_services.py` loads every service's and every profile's config fragment and fails on an unknown key, `HttpStub.start` raises, and `Probe.rows_above` refuses. The fourth is a judgement call and is the one to argue about before writing the stub, not after:

**Point the daemon at it through a `config()` fragment of keys `load_config` reads.** The config is an input on every shape now: `istota setup` writes it for an operator, and the testbed writes it for a stack, from a base held equal to setup's output (`tests/test_testbed_config.py`), then each service's `config()`, then the profile's own `config`. An unknown key is only a warning at load, so a fragment naming one would boot a stack silently ignoring the setting; the guard loads every fragment and fails on that warning. Two services setting the same key is refused. A service with nothing to configure (ntfy is a per-user secret, feed URLs are DB rows) returns an empty `config()` and says in its docstring why, because an empty one otherwise reads as an oversight.

**A stub bound to anything but loopback must be given a credential to expect.** `HttpStub.start` raises otherwise. Both compose tiers bind all interfaces so a container can reach the stub, which on a laptop on a shared network is an open listener — and in the forge stub's case one running `git http-backend` with `GIT_HTTP_EXPORT_ALL`. It also gives `tests/smoke/test_secret_isolation.py` the name of every secret the session published, which is what it sweeps the model transcript for.

**A negative assertion takes a watermark and a discriminating column.** `Stack.reset` returns `Probe.watermark()`, `MAX(id)` per table, and the fixture stashes it as `stack.mark`; `Probe.rows_above(table, mark, **filters)` refuses to run with no filter. Both halves are needed. Under a session-scoped stack, "no reply was sent" against `sent_emails` reads the previous scenario's rows, because nothing truncates a framework table — and a watermark on its own still catches a row one of the daemon's background pollers made during the test. `source_type`, `conversation_token` and `to_addr` are the columns that discriminate in practice.

**Do not stub a service whose client negotiates with it.** `nextcloud/capabilities.py` means the client asks before it acts, so a stub answering wrongly steers the daemon down paths no test chose; that is why the full shape runs a real Nextcloud, and why the mail service is a real IMAP/SMTP server in a container rather than something we wrote. The rule is not "never stub". `gitlab` is spoken to by a real `glab` and a real `git`, and `ntfy`'s whole assertion is about header bytes, which a recording stub sees better than a real server would.

`reset()` runs before each test rather than after, so a failed test's state is still there to inspect; it must be cheap and total, because a reset that leaves one mutation behind is a cross-test dependency that gets diagnosed as flake. Anything the daemon writes *inside* the container is the service's to declare too — a host-side stub can rebuild its own state and cannot reach the checkout the model cloned into `/data/repos` on the previous test.

### Writing a scenario

A scenario declares the stack it wants with a marker and imports nothing from `testbed`:

```python
@pytest.mark.profile("forge")
@pytest.mark.script([{"text": "on it"}, {"bash": "git status"}])
def test_the_thing(stack):
    task_id = stack.submit("do the thing")
    task = stack.probe.wait_for_task(status="completed", task_id=task_id)
    assert task["status"] == "completed", stack.diagnostics(task)
```

**`@pytest.mark.script` is what the model answers**, turn by turn. Omit it and the fixture installs `DEFAULT_SCRIPT`, one plain answer — right for a scenario that only needs a task to run to completion. For a script that depends on something invented at run time, call `stack.script(...)` inside the test instead of declaring it on the marker.

**Filter `wait_for_task` on something that identifies your task** — `task_id`, or `conversation_token`, or `id_above`, or `talk_token` for a Talk room you know only by its Talk token (the task stores the room's minted id, which `Probe.talk_room` resolves). Not on `user_id` alone: the scheduler queues its own work for the same user at startup, which is how the first smoke tests came back asserting against a `scheduled` row nobody wrote. `wait_for_task` also watches every terminal status alongside the one you asked for, so waiting for `completed` on a task that already failed returns the failure immediately rather than spending the whole timeout and then reporting "nothing reached completed", which says nothing about why.

**A negative assertion needs `stack.mark`**, the watermark `reset` returned, *and* a discriminating column — see the third rule above.

`@pytest.mark.profile("full", fresh=True)` buys a private stack torn down at test end, for anything asserting on start-up behaviour. Note what that costs on the full shape: a fresh six-container boot per test. Where a whole file shares one start-up stack, take a module-scoped fixture calling `stacks.get(profiles.FULL, fresh=True)` instead — `tests/full/test_provisioning.py` is the worked example.

### The email suite

The email suite drives every sender class and gate of email on rooms through the deployed daemon, against a real mail server and a scripted model. Run it with:

```bash
uv run pytest -m testbed -n0 tests/testbed/test_email_intake.py tests/testbed/test_email_prompt_push.py
uv run pytest -m smoke -n0 tests/smoke/test_email_*.py
uv run pytest -m full -n0 tests/full/test_email_rooms.py
```

The wire tier covers intake (who is asked, recorded or held, and who becomes a participant). The lean files cover what needs a task to finish: replies and their recipients, the gate answered by mail, the outbound gate, the email note and the notification pushes. On lean the host has no private room, so every note is a `private-note:<task>` bell row. The full file signs the host in through the web app and creates three rooms: a private room pinned as the default, a second room of the host's own, and a room shared with a second user. It covers the note in the private room, draft release and discard through `/chat/drafts/{id}` (for a thread reply and for an `email send` to a stranger), the hidden read-only thread room, `about_room`, the private park, the web confirm route, a `room post` into a thread refused, and the gate prompt in the Talk alerts room.

Scenarios share `tests/support/email_flow.py`: `person` and `send` put a mail on the wire with an `[e2e:<nonce>]` marker in its body, `route` scripts the model's turns for the request carrying that marker, and `assert_outcome` checks eight dimensions of one mail and reports every mismatch. Turns are routed by marker rather than served in order, because a background poller can otherwise take a scenario's turn. The full rules, including how a negative is read after the worker's completion line, are in `.claude/rules/testbed.md` under "The email suite".

### When a stack fails

`stack.diagnostics(task)` is the one call worth reaching for first. It assembles the task row, the daemon log and every service's own `describe()`, because a scenario that prints only the task row reports "the task failed" identically for a denied wrapper, a token that never arrived and a stub that answered 501. Pass it as the assertion message rather than calling it after the fact. `stack.logs(tail=...)` gets the daemon log alone.

Three failures are harness conditions rather than code defects, and each says so:

- A bare `pytest.fail(..., pytrace=False)` out of the `stack` fixture means the reset could not quiesce. The line worth reading is the task-id list.
- A `TimeoutError` out of `Stack.script` counts barrier refusals and turns served before the scenario submitted anything. It is the tier's most confusing failure and its most informative message.
- A `StackError` naming a conflicting process variable means your shell exports something that outranks the env-file — an exported `ISTOTA_BRAIN_KIND` would run the tier against the real API. Read it as "the scrub does not cover this one", not as a `.env` to go and clean up.

Every session prints two diagnostic lines of its own: how many `docker compose exec` calls the probe made, and how long each profile waited on which service to come up.

**There is no way to keep a lean stack alive for inspection.** `ISTOTA_TESTBED_KEEP` is full-shape only, keeps volumes rather than containers, and `tests/full/` refuses to run under it. Lean project names are random, and once the session that owns one has exited, the next session's sweep reaps it.

### Prompt goldens

`tests/test_prompt_golden.py` runs in the default suite against no container and no model. `execute_task(..., dry_run=True)` returns **both halves** of the assembled prompt as the second element of its four-tuple, behind a `[DRY RUN] Would execute with prompts:` line the test strips, rendered by `executor.render_composed_prompt` under fixed `===== SYSTEM =====` and `===== USER =====` labels — emissaries, persona, channel guidelines, the storage vocabulary, eager skill bodies, the on-demand menu and the rules block in the system half, conversation context, memory and the request in the user half — and each case in `CASES` snapshots the labelled pair into `tests/golden/prompts/`. One file per case rather than twenty-six: separate files would double the matrix and make text lost from one half or duplicated into both harder to see. The point is the failure substring assertions decay away from: a layer that silently stops being included, and now also a layer that quietly changes which half it is in.

A diff is a failure. An intentional change is a reviewed golden update:

```bash
uv run env ISTOTA_UPDATE_GOLDEN=1 pytest tests/test_prompt_golden.py -n0
```

`env` goes *inside* the `uv run` rather than in front of it as a shell assignment, and on a deployment with a devbox that is the difference between rewriting and not. `uv` is in `DEFAULT_SHIM_COMMANDS`, so there it is a shim handing the argv to the exec server in the container, and `devbox.exec_protocol` carries no `env` field — deliberately, and pinned by a test — so nothing set in the calling shell arrives. The run compares instead of rewriting, and every golden the change touched comes back red with nothing to say the switch was never seen. In the argv the assignment survives, and on a host with no devbox the two forms are the same command. `tests/support/env_isolation.py` ate this same variable in-process until it was named in the keep-list, with the same symptom.

Commit the resulting diff and review it like any other change. `-n0` is not optional: the orphan check has no ordering relationship with the writers under xdist, so a regeneration that adds or renames a case reports missing goldens from the run that was supposed to create them. The variable is parsed by an `updating()` helper that takes the same affirmative and negative words as `PRECOMMIT_SCANS_REQUIRED` and raises on anything else, so a stale `ISTOTA_UPDATE_GOLDEN=0` in a shell cannot quietly turn every golden into a rubber stamp.

**`dry_run` returns after assembly rather than instead of it**, so everything assembly calls is live. The first version of this module opened two real HTTPS connections per Nextcloud-backed case while its own header said it ran against nothing — `read_user_memory_v2` returning None led to `ensure_user_directories_v2` and an OCS share POST. A golden path that reaches a network socket is a golden that lies about running against nothing, and the fix is to turn the live path off through configuration rather than to mock it. An autouse `_no_sockets` fixture records the attempt, refuses it, and asserts at teardown; recording rather than only raising, because every caller on that path swallows exceptions for graceful degradation, so a guard that merely raised would be caught and the property would revert to a claim nobody checks.

One product gap is held here by a named test rather than fixed, so a fix arrives as a reviewed golden diff and turns it red instead of passing silently: `custom_system_prompt` cannot change the assembled prompt at all, because it is read at brain-request assembly well past the `dry_run` return — not a defect, since that is the brain's system prompt rather than the task prompt, but the identity is asserted so that a change routing it into the task prompt is visible.

The gap that used to sit beside it is closed. `format_cli_skills` applied neither the capability gate nor the effective disabled set, so a Nextcloud-free install was told `istota-skill nextcloud` exists in the same prompt that omitted the skill from the on-demand menu; the test holding that shape went red on the fix, which is what it was for. Both producers read one derivation now, and the `Room:` line names `istota-skill rooms list` only where that skill is enabled. It applies the same *disabled set* as the menu rather than the menu's whole gate — the experimental and dependency gates are not folded in, which `advertised_cli_skills`' docstring records.

If you add a golden case, note that the synthetic catalogue carries a `rooms` skill deliberately. The `Room:` line names that CLI and emits the clause only where `rooms` is in the effective index, so a catalogue without it would make every `room_*` golden snapshot the gated form and quietly stop covering the ungated sentence. The gated form is a unit case in `tests/test_prompt_room_identity.py` instead.

### The upgrade tier's anchor

`scripts/test-upgrade.sh` boots the current image over an older release's `config.toml` and database. An update keeps the operator's `config.toml` as it is, so new code can run against a config written months earlier; every other tier writes a fresh config, and a fresh config is current by definition.

The anchor is the tag in `scripts/upgrade-floor` (v0.35.0 at the time of writing). That file is the statement of how far back an upgrade is supported, and it moves only when someone bumps it, so it can be months behind the current release. Bump it deliberately, and never to make a red run green without reading why it went red. There used to be a second, near anchor (the merge-base with the default branch, the `code` shape) for the span the bare-metal auto-update cron crossed; it went with that cron.

```bash
scripts/test-upgrade.sh                                 # from the floor
scripts/test-upgrade.sh --from-floor --shape volume     # the same, named; before a release
scripts/test-upgrade.sh --from v0.38.0 --shape volume   # reproduce a specific report
```

The old release's `config.toml` comes from whatever that release wrote it with. Up to the release that made the config an input, its `entrypoint.sh` rendered it on boot, and the harness runs that entrypoint against a small Nextcloud stub. From that release on (v0.57.0 is one), the entrypoint refuses to start without a config, so the harness runs the release's own `istota setup --yes` instead, with the release's `src/` ahead of the image's installed copy. `--from` with the most recent release therefore works, and is the upgrade most installs take. One difference from a real install: run without `--vm-dir`, setup writes the credentials into `config.toml`, where a VM install keeps them in `secrets/`.

The assertion is not "reproduces ISSUE-263". `resolve_real_bin`'s fallback to the image's own binary directory is what makes such an upgrade clean, so that criterion is unreachable against current code — the fix working, not a gap in the test. What is asserted is that no check fails, and that `developer.forge_config_drift` reports `WARN` naming both the stale configured path and the resolved one. That warning is the signal ISSUE-263 never had. A witness about a change needs an anchor from before that change. A `--from` release that already has it (a config naming the forge paths, a schema unchanged since, a migration's table) skips that witness, through `require_the_anchor_predates` in `tests/image/test_upgrade.py`; on the floor the same condition fails, since the floor must predate all of them.

### Group briefing upgrade witness

`scripts/qtest scripts/test-upgrade.sh --from-floor --shape volume` includes `TestGroupBriefingsUpgrade`. It seeds the floor release's actual schema with personal schedules, a legacy opt-out, a publishing job and timestamped shared content. Separate image processes initialize and import, publish with partial SMTP outcomes, restart, retry failed delivery, acknowledge uncertain delivery and roll back the producer retirement. The witness asserts that the old schema lacks the group tables and columns, new exclusions default empty, CRON respects retirement, import preserves edits, and retries preserve the edition and send identities without model calls. SMTP is replaced at its provider boundary; no live mail, model or Chrome service is exercised.

Use a current image built from the tested commit. The image fixture's tag includes HEAD and the Dockerfile, but does not hash uncommitted source edits. Build after committing a fix, or rebuild before supplying `ISTOTA_IMAGE_TAG`. The scoped negative control builds `docker/test/Dockerfile.no-forge` with `--build-arg BASE=<tested-image>` and runs the same driver with `ISTOTA_IMAGE_TAG=<control-image>` and `-- -k test_no_check_fails`. It must fail specifically on `developer.forge_binaries`, rather than on a fixture or startup error.

## The frontend suite

`web/` is checked independently of Python — a change touching only one half need
only run that half:

```bash
npm --prefix web run lint:design   # design-language lint (raw colours, tokens)
npm --prefix web run check         # svelte-check
npm --prefix web run test -- --run src/routes/<area>/   # vitest, scoped to the touched route
npm --prefix web run format:check  # prettier
```

The scoped vitest run is what a frontend change closes on. The whole vitest run is `scripts/qtest npm --prefix web run test`, and like the full Python suite it runs only when someone asks for it.

Needs `npm ci` in `web/` first. There is no wrapper script over the two halves —
`.claude/verify.sh` was tried and removed, because scoping and runner fallback
inside a wrapper hid which runner produced a failure. Run the commands directly;
the full set is listed in `AGENTS.md`.

## Test patterns

**Real SQLite via `tmp_path`**: No database mocking. Tests create real SQLite databases initialized from `schema.sql`. This catches actual SQL issues that mocks would hide.

**`unittest.mock` for external dependencies**: HTTP calls, subprocess invocations, and file system operations outside the test directory are mocked. One seam is the exception and has its own double, because a mock there accepts arguments the real service refuses — see "Room shapes, and the Talk double" below.

**Class-based tests**: Tests are organized in classes grouping related scenarios.

### Room shapes, and the Talk double

A room is one conversation bound to several surfaces, and it borrows its canonical identity from the surface it was created on. On an ordinary Talk room `rooms.token` and the `talk` binding's `surface_ref` are the same string. On a room created in web chat and later promoted to Talk they are different, and that difference is the only thing separating a delivery that resolved the binding from one that handed the canonical token to the Talk API and got a 404. That was ISSUE-400, and no test in the tree could see it, because every test built the first shape and the `MagicMock` standing in for the Talk client accepted any string.

Two builders in `tests/support/rooms.py` write what the real producers write — `record_inbound`'s room branch and `webui.app._chat_promote_to_talk` — pinned by `tests/test_support_rooms.py` diffing every table a builder writes. That includes the `room_members` row, which arrives from `db.register_room` rather than from a call in the builder: a room with no member row is invisible to `db.list_member_rooms`, so a test asserting through the web room listing would fail for a reason having nothing to do with what it was testing.

```python
from .support.rooms import plain_talk_room, promoted_room

room = plain_talk_room(conn, "testuser")     # canonical == talk_ref
room = promoted_room(conn, "testuser")       # canonical is 'web-…', talk_ref is not
```

Both return a `RoomShape` carrying `canonical`, `talk_ref`, `origin`, `name` and a `diverges` property. **Which one to use is decided by what the test claims**, not by preference:

- **Parametrize over both** where the test asserts *where* something landed. That is the set that gains coverage: the promoted case fails on a misroute, and the plain case is what says an ISSUE-400-shaped failure is shape-specific rather than a test that breaks under any change. A mutation that misroutes on every shape reddens both, which is the answer you want, not a broken control.
- **A plain room** where the test is about content or ordering and makes no destination choice. It costs nothing and picks up the double's guard for free.
- **A promoted room alone** where the shape is what makes the scenario exist — a mirror leg only exists on a room bound to two surfaces, so there is no plain case to parametrize over.

A third shape neither builder makes: a Talk-origin room a user later also opens in web chat, so it carries a web binding while `canonical == talk_ref`. Add it when something needs it rather than faking it locally.

The `fake_talk` fixture puts `tests/support/talk_double.py`'s `FakeTalkClient` behind every `get_talk_client` binding: both module-level ones (`transport/talk/__init__.py` and `transport/talk/inbound.py` — patching only the first leaves the whole poller on the real factory) and the definition site in `async_runtime`, which is what reaches the one remaining function-local importer (`commands`' `!search`), since a function-local import resolves the name at call time. `webui.app._delete_from_talk` was the second until ISSUE-407 and now builds both its clients itself. It is not autouse, it reads the `db_path` fixture's database, and it clears the two process-lifetime caches sitting in front of the seams. One rule on every method taking a token: accept it if it is a live `talk` `surface_ref` in `room_bindings` or if it is in `known_channels`, otherwise raise `UnknownTalkRoom` and record the attempt with `refused=True`.

**Assert on `calls`, never on the absence of a raise.** The product swallows: `TalkTransport.deliver` catches and returns None, `scheduler.edit_talk_message` catches and returns False, `inbound._post_ack` catches and logs. A refusal is swallowed exactly as a real 404 would be, so a test that only reaches the end of the function proves nothing. Pair every count with `refusals == []` as well, because a post refused for naming the canonical token reads exactly like a post correctly suppressed.

Two escape hatches, and they are not interchangeable:

- **`known_channels` is data and needs no justification.** Plenty of tokens are legitimately unbound and are ordinary product behaviour: `alerts_channel`, `log_channel`, the first briefing token, `default_destination`, an auto-detected 1:1 DM, and a room `rooms/provision.py` created that the Talk poller has not yet seen. Name the channel and move on.
- **`strict=False` needs a stated reason on the line.** It accepts everything, so it removes the guard for that test rather than widening it, and under it `refused` is False on every row and the `refusals` list says nothing at all. It is for the genuinely unmodellable case, a token that names nothing anywhere. As of the delivery conversion nothing outside the double's own test file uses it, which is the state to keep: a routine opt-out is not a guard.

**The web process needs the second fixture, `fake_talk_web`.** `webui/app.py` constructs `TalkClient(...)` directly in eight places — the promote path that creates the promoted shape, the post-as-user mirror, the read push and pull, the rename propagation, the message delete's two legs and the liveness probe — and most take a per-user OAuth bearer token, so there is no factory to patch and the class itself is the seam. `fake_talk_web` depends on `fake_talk` and additionally replaces `istota.nextcloud.talk.TalkClient`, so one double stands behind both; a web test using `fake_talk` alone still reaches the real client. Two things the test still does itself: point `webui.app._config` at a config on the same `db_path`, and store a token for the user, since `webui.tokens.feature_enabled` gates every one of those paths before a client is built.

Every construction returns **the same instance**, which is what lets `calls` span an attempt and its retry. `constructions` is the history (`bearer_token`, `timeout`), `TalkCall.bearer_token` is what pins one call to one construction, and `created_tokens` holds what `create_conversation` minted — bound to nothing, deliberately, so `_chat_promote_to_talk`'s `add_participant` and seed post are refused unless the product wrote the binding first.

**A bearer client can fail two ways, and the double keeps them apart.** `_post_as_user` and `_mark_read_as_user` each force-refresh the token once on a **401** and retry, so a double whose only unhappy answer was `UnknownTalkRoom` would turn a stale credential into a misroute and delete that coverage without failing anything. `bearer_rejections` maps a credential to the status the server answers with; the answer raises `httpx.HTTPStatusError` and is recorded as `TalkCall.status`, never as `refused`, so `refusals == []` goes on meaning "nothing that reached the room check was misrouted". Read that qualifier literally: the credential is checked first, as Nextcloud does it, so a call that was both stale-credentialled and misrouted never reaches the room check and leaves `refusals` empty. A test setting `bearer_rejections` pairs `refusals == []` with `auth_failures`; the ~30 existing assertions elsewhere are unaffected, since membership is what is tested and no other test registers a key for the bot.

**The `None` key is the bot's basic auth** (ISSUE-407), not "no credential". The bot carries one and Nextcloud refuses it exactly as it refuses the user's, which is what makes two product branches expressible: `_delete_from_talk`'s "both legs refused and nothing went wrong" — distinct from "a leg errored", which is the state ISSUE-407 was reporting as the first — and `_talk_conversation_verdict`'s `bot_removed`. Its sibling `gone` is still not drivable, and the blocker is the shared-instance hazard below rather than the 404: the user client built *inside* the verdict leaves its bearer on the one instance, the outer bot client picks it up, and refusing that token then refuses the `create_conversation` the verdict was meant to authorize.

**One coroutine at a time.** Every construction returns the same instance, so `bearer_token` is a field two in-flight calls would share: `constructions` would interleave and a call would record whichever construction ran last. Nothing hits that today, because these tests drive the coroutines directly rather than through an endpoint — but `chat_read_all_rooms` fires one `_push_read_to_talk` per moved room, so an endpoint-driven test would, and it wants a per-construction facade over a shared ledger before it can read `constructions` positionally.

```python
async def test_a_401_forces_a_refresh_and_retries_once(fake_talk_web, room, ...):
    fake_talk_web.bearer_rejections["stale-at"] = 401
    ...
    assert [c.bearer_token for c in fake_talk_web.constructions] == ["stale-at", "fresh-at"]
    assert fake_talk_web.refusals == []          # a stale token is not a misroute
```

`tests/test_web_talk_seams.py` is the file that drives these. **The fixture reaches all eight sites and drives seven**, which is the honest form of the claim:

- **The rename propagation** in `chat_update_room` lives inside the `PATCH /chat/rooms/{id}` handler, so reaching it needs an ASGI-driven test rather than a direct call. It resolves its token through `_room_talk_binding`, which is exactly the canonical-vs-`surface_ref` question, so it is worth adding.
- **`_talk_conversation_verdict`** has its `bot_removed` verdict driven, through the bot's basic-auth key above. Its `gone` verdict is not, for the shared-instance reason given there.

Also still uncovered: nothing puts the double behind a `!search` through `commands` — the `async_runtime` patch *reaches* it, but `search_messages` is on no seam and not on the double, so such a call gets an `AttributeError` — and the double still accepts a dead binding (ISSUE-401), by the same rule that makes it accept a live one.

One product defect the instrument found, filed as ISSUE-403 and since fixed: `_delete_from_talk` built its user-scoped client inline as an argument and never closed it, alone among the sites of the time, so every web message delete in a Talk-bound room leaked the `httpx` pool behind it. Its neighbour was worse and became ISSUE-407: the bot leg took the runtime's singleton from a coroutine `_fire_and_forget` had scheduled on uvicorn's loop, so in the web process the DELETE went out and the answer could never be read. Both legs now build and close their own client, and the tests assert construction and close counts together on all three of `_attempt`'s exits.

## Shared fixtures (`conftest.py`)

| Fixture | Purpose |
|---|---|
| `db_path` | Initialized SQLite database from schema.sql |
| `db_conn` | Database connection |
| `make_task` | Factory for creating test tasks |
| `make_config` | Factory for creating Config objects |
| `make_user_config` | Factory for creating UserConfig objects |
| `fake_talk` | A Talk client that refuses a token Nextcloud would refuse — see "Room shapes, and the Talk double" above |
| `fake_talk_web` | The same double, additionally behind `web_app`'s own `TalkClient(...)` constructions |

Several autouse fixtures in `tests/conftest.py` apply to every test whether you ask for them or not. Among them: `_no_network_symbol_lookups` (fails a test that tries to resolve a ticker symbol over the network), `_reset_async_runtime_singletons` (drops the persistent asyncio loop and pooled HTTP client between tests), and `_reset_expunge_warning_latch` (clears the once-per-process IMAP expunge warning).

## Testing skills

Skill loader tests require isolation from bundled skills:

```python
# Pass bundled_dir to isolate from bundled skills
index = load_skill_index(skills_dir, bundled_dir=_empty_bundled(tmp_path))
```

Executor tests set `bundled_skills_dir` on the Config object to an empty directory to isolate from bundled skills.

## TDD workflow

For new features:

1. Read existing codebase structure and test patterns
2. Write failing tests covering happy path, edge cases, and error handling
3. Run tests to confirm they fail
4. Implement the feature
5. Run tests and iterate until all pass
6. Run `ruff check --output-format concise src tests testbed docker/browser docker/devbox docker/istota scripts`, plus the `web/` checks above if the change touched the frontend
7. Commit
