# Test tiers

The tests that an ordinary `uv run pytest` leaves out: what each marker needs, how to run it, what it covers, and how it is proven able to fail. [Testing](testing.md) has the ordinary run.

## Markers

`addopts` in `pyproject.toml` leaves nine markers out. Each has its own prerequisite, so you select them one by one.

| Marker | Needs | Command |
| --- | --- | --- |
| `integration` | A live Nextcloud, Garmin credentials, or a running [devbox](#integration), from a host shell | `uv run pytest -m integration` |
| `live` | A Claude Code credential or an API key. It costs money | `uv run pytest -m live -n0` |
| `linux` | A Linux kernel and a usable bubblewrap; for the cgroup tests also a delegated cgroup v2 subtree. Docker only where the kernel comes from a container | `scripts/test-linux.sh` |
| `image` | Docker | `uv run pytest -m image -n0` |
| `smoke` | Docker | `uv run pytest -m smoke -n0` |
| `full` | Docker and the network | `uv run pytest -m full -n0` |
| `testbed` | Docker, but no Istota image | `uv run pytest -m testbed -n0` |
| `vm` | `limactl` (Lima 2.3 or later) on an Apple silicon Mac, and the network | `scripts/test-vm.sh` |
| `ml` | The `memory-search` or `whisper` extra | `uv sync --all-extras && uv run pytest -m ml` |

A tenth marker, `requires_dac`, is not left out. Its tests skip themselves where the process can bypass permission bits, which is the case for root in the Linux container.

`image`, `smoke`, `full`, `testbed` and `vm` require `-n0`. Their fixtures live for one session and build one tagged image, start one set of containers or drive one VM, so parallel workers would race for them. Their `conftest.py` files refuse a parallel run.

## Deployment tiers

Six tiers answer whether the thing that is deployed matches what the code assumes, and the `testbed` tier talks to a real mail server. None of the seven runs by itself.

```bash
scripts/test-linux.sh                        # The suite and the linux tests, on a Linux kernel
uv run pytest -m image -n0                   # The contract of the built images
uv run pytest -m smoke -n0                   # End to end, on the lean stack
uv run pytest -m full -n0                    # End to end, with a real Nextcloud
uv run pytest -m testbed -n0                 # Email against a real IMAP and SMTP server
scripts/test-upgrade.sh                      # The current image over an older release's state
scripts/test-vm.sh                           # The stack on a VM set up by host/provision.sh
```

Each needs Docker or a VM, except the Linux tier where it runs natively. **A sandboxed task can run none of them.** No Docker socket is bound into a sandbox, and the task's own sandbox switches off the nested user namespace that a second bubblewrap needs. `scripts/test-linux.sh` and `scripts/test-upgrade.sh` refuse with exit code 75 when `ISTOTA_SANDBOXED` is set. That code means that the tier did not run, not that a test failed. No value of `ISTOTA_LINUX_TIER_MODE` changes this.

When a change touches the sandbox, the network proxy, the skill proxy, a migration or the image and you cannot run the tier, say so in the merge request, name the tier that covers it, and ask for the run before the merge. Do not report the default suite as evidence for such a change: it replaces the bubblewrap probe and checks an argument list, so it never enters a sandbox.

## When to run each tier

| Tier | Run it when you touched | Cost |
| --- | --- | --- |
| `scripts/test-linux.sh` | The sandbox, the network proxy, the skill proxy, a task's cgroup, or anything else that differs on Linux | Minutes: the whole suite, in a container on macOS and on the host on Linux |
| `-m image` | A Dockerfile, the entrypoint, `istota setup`, or where a program is installed. Also before a release | Under a minute with a warm cache |
| `-m image --platform amd64` | The same, on an amd64 host only. Not on a Mac: it takes over an hour under emulation, and the sandbox tests fail because bubblewrap cannot start | On a Mac, a plain `-m image` covers the same assertions |
| `-m smoke` | The developer skill's forge programs, the sandbox, the entrypoint, the compose files, ntfy, feeds, or outbound email | A few minutes: one start for each profile |
| `-m full` | `entrypoint.sh`, `provision-nc.sh`, `docker-compose.yml`, Talk, Nextcloud storage or shares, or the first start. Also before a release | Minutes, most of it one start of six containers |
| `-m testbed` | Inbound email: routing, threads, the confirmation gate, or anything in `skills/email/` | About half a minute |
| `scripts/test-vm.sh` | `host/`, `ansible/`, the run contract, ingress, the rclone mount, or the devbox egress rules | Tens of minutes the first time, then minutes |
| `scripts/test-upgrade.sh` | A migration, a config key, or how `config.toml` is written | Seconds once the old release is captured |
| `scripts/test-upgrade.sh --from-floor --shape volume` | Before a release | The same |

The costs are from one arm64 machine.

A run removes the images it built when it ends, and drops build cache that was unused for 48 hours. `ISTOTA_KEEP_TEST_IMAGES=1` keeps them. An image named in `ISTOTA_IMAGE_TAG` was not built by the run, and stays.

## `integration`

The devbox tests are the only ones that reach a real development container. Run them from a host shell:

```bash
uv run pytest -m integration tests/test_skills_devbox_integration.py -n0 --devbox-user=<user>
```

`--devbox-user` names the socket to use and says that the tests must run: a missing config or a transport that does not answer then fails the run. Without it, the file skips. A sandboxed task cannot run these tests, because it cannot see the config that names the socket.

## `live`

| File in `tests/live/` | Checks |
| --- | --- |
| `test_claude_code_append_system_prompt.py` | The CLI follows an instruction that only the appended system prompt file carries, and fails when the file is missing |
| `test_claude_code_read_image.py` | A `Read` of an image gives the model an image, not a path. It reads the CLI's raw stream for the image block and does not judge the answer |
| `test_speech_gate_windows.py` | The speech gate's verdicts on fixed room windows. A failure is a reason to read the window and the prompt, not proof of a regression |

The tier skips where it finds no credential. On macOS it often finds none although the CLI is signed in, because the login keychain gives the token to one application only. `ISTOTA_LIVE_TIER=1` says that this machine can run the tier, and turns each skip into a failure.

Evaluations of the two brains, such as tool use and prompt comparisons, are in a repository of their own, `istota-test-harness`.

## `linux`

`scripts/test-linux.sh` runs `ruff`, `mypy` and then the suite with the Linux tests. It passes its arguments to pytest, so `scripts/test-linux.sh -m linux` runs the Linux tests alone. Run the whole tier under `scripts/qtest`, because it uses every core.

| Variable | Effect |
| --- | --- |
| `ISTOTA_LINUX_TIER_MODE` | `auto` (the default), `native` or `container` |
| `ISTOTA_LINUX_TIER_PRINT_MODE` | An affirmative word prints the mode that would be used and runs nothing |
| `ISTOTA_LINUX_TIER_DEPLOYMENT_CONFIG` | One more config path that marks this machine as a deployment |
| `ISTOTA_TEST_IMAGE` | The tag of the test image |

`auto` is native where the host is Linux and bubblewrap can make a user and a network namespace, and a container otherwise. Container mode builds `docker/test/Dockerfile` and mounts the checkout read-only. Native mode uses the worktree's environment and no Docker, and needs `bubblewrap git sqlite3 procps` on the host.

On Linux, native mode tests more. In the container bubblewrap runs as root and makes no user namespace, `--disable-userns` is dropped because the kernel setting it needs is read-only there, and the `requires_dac` tests skip.

**`auto` refuses with exit code 75 on a machine that runs Istota.** The tier starts real namespaces and uses every core, beside the daemon. It looks for a config at `/etc/istota/config.toml` and `~/.config/istota/config.toml`, for active units with the names a bare-metal install used, and for the stack in `docker ps`. To go on, choose `ISTOTA_LINUX_TIER_MODE=container` or `ISTOTA_LINUX_TIER_MODE=native` yourself.

**The cgroup tests** need a subtree they may write to. In container mode the driver makes one, checks that it can set a limit in it, and exports `ISTOTA_TEST_CGROUP_ROOT`. If that variable is set and the subtree does not work, the tests fail. If it is unset, they look for the process's own subtree and skip when there is none. Docker without `SYS_ADMIN` loses these tests only. In native mode the driver never rearranges the host's cgroups, so give the run a subtree of its own:

```bash
systemd-run --user -p Delegate=yes --pty scripts/test-linux.sh
```

## `smoke` and `full`

Both start the shipped `docker/docker-compose.yml` with the additions in `testbed/compose/`, from a config the testbed writes. `smoke` runs the lean stack: the daemon with local storage, and the web app and nginx only for a test that asks for them. `full` adds a Nextcloud and runs Istota connected to it.

`smoke` is the tier that enters the shipped sandbox. Its tests read from inside a live task that the database directory is an empty read-only file system, that another user's repositories are not there, and that the task can read its own prompt directory and neither change it nor see a neighbour's. A run where the sandbox was skipped fails all three.

`tests/smoke/test_forgejo_e2e.py` runs the commands of the `gitea` skill against a real Forgejo and reads the result from the server. It takes the commands from the skill's text, so a wrong one there fails here. It starts no Actions runner, so the log of a finished job is not covered, and it does not run Gitea itself.

`full` needs the network because the Nextcloud fixture installs two apps from the app store at first start. Its provisioning script ignores failed commands, so `tests/full/test_provisioning.py` checks each result by name.

## `testbed`

This tier builds no Istota image and starts no stack. It runs a small mail server in a container and calls the inbound poller and the email skill against it, over a local SQLite database. It is the only one that covers IMAP and SMTP on the wire.

## `vm`

`scripts/test-vm.sh` starts a Lima VM named `istota-vm-1`, lets `host/provision.sh` set it up, deploys a signed snapshot of the checkout with `istota-stack update`, and moves the stack through its ingress and storage modes. `tests/vm/test_public_address.py` gives the local mode a public name, signs in at it through the loopback port as a proxy would, and probes what the tunnel's container can reach. It uses no Cloudflare account, so a request that comes through Cloudflare is not covered by any tier. It keeps the VM between sessions. With no arguments it runs `tests/vm`; otherwise it passes them to pytest. `ISTOTA_VM_KEEP_RUNNING=1` leaves the VM running at the end.

## `scripts/test-upgrade.sh`

Boots the current image over an older release's `config.toml` and database. An update keeps the operator's config as it is, so new code runs against settings written months before. Every other tier writes a fresh config.

```bash
scripts/test-upgrade.sh                                 # From the oldest supported release
scripts/test-upgrade.sh --from-floor --shape volume     # The same, in full
scripts/test-upgrade.sh --from v0.38.0 --shape volume   # From one release
```

| Option | Effect |
| --- | --- |
| `--from TAG` | The release to start from |
| `--from-floor` | Start from the tag in `scripts/upgrade-floor`. This is the default |
| `--shape volume` | The only shape, and the default |
| `--platform` | The platform of the image |
| `--refresh` | Capture the old release again |
| `-- ARGS` | Pass the rest to pytest |

`scripts/upgrade-floor` holds the oldest release from which an upgrade is supported. It moves only when somebody changes it. Never move it to make a red run green without reading why it was red.

The tier asserts that no doctor check fails after the upgrade, and that `developer.forge_config_drift` warns with both the old configured path and the path in use. A test of one change needs a release from before that change. With `--from`, a release that already has the change skips the test; at the floor that is a failure.

Build the image from the commit you test. Its tag has the commit and the Dockerfile in it, and not your uncommitted edits.

## Negative controls

A test of a built image or a running stack tells you little when you read it: the assertion can be true for a reason you did not think of. So the image, vm and stack tests have controls. Each breaks one thing on purpose and names the exact tests that must fail in pytest's own summary. Many also name tests that must stay green, which shows that the failure came from the break and not from a start that never worked.

A control that passes with a green tier has found a test that cannot fail.

### The images

`scripts/test-image-negative-control.sh` with no argument first runs the Istota image without `/usr/local/lib/istota_forge`, then an image whose drop to the daemon's user does nothing, then every group below except `browser-uid`. With a name it runs one group. Run the image tier first, because the controls are built on its images.

| Name | Breaks |
| --- | --- |
| `amd64` | The first two images and the `devbox` group, built for that platform |
| `devbox` | The ten devbox controls below |
| `run-contract` | Each line of the container's run contract in the compose file, one at a time |
| `secrets` | The rule that no credential is in a container's settings: one is passed through `environment:`, where `docker inspect` shows it |
| `rendered-config` | The rule that the entrypoint leaves the operator's config as it is: this one appends to the file |
| `web-setup` | The setup server's check of the setup code, so that it takes any code |
| `document-render` | The page that turns a document into an image. Needs `web/build-render` |
| `group-rooms` | The migration to rooms owned by a group: one control converts every linked room, one adds a column unlike the schema's |
| `cli-harness` | The checks around the `claude` CLI's tool server, and around a note sent to a running CLI. Two are on its network: `cli-in-the-daemons-network` leaves the CLI the daemon's, and `web-in-the-cli` has the CLI start the WebFetch server |
| `cli-witness` | What keeps the CLI's credential from a task's tools, in four controls: tools run in the CLI's own process, the credential stays in the environment a direct caller hands on, the sandbox of the reviewer and the document reader is skipped, and the CLI gets no network namespace |
| `browser-console` | The socket of the admin's browser console |
| `browser-uid` | What the browser's own user is kept from |
| `plugins` | The rule that no interpreter has the plugins directory on its path |
| `forgejo` | The forge programs, for the tests on a real Forgejo. Every one that uses `tea` must fail, and the one that uses git alone must pass |
| `tls-groups` | The key exchange groups in the nginx config, and the OpenSSL version |

The script's header says more about each.

The devbox needs ten because its tests assert separate things, and no single broken image reaches all of them:

| Control | Turns red | Why it is separate |
| --- | --- | --- |
| `Dockerfile.devbox-no-forge` | The six forge version assertions | `/usr/local/bin/gh` is a copy of the wrapper, so removing the directory leaves four other assertions green |
| `Dockerfile.devbox-stale-wrapper` | The wrapper's byte comparison | The file is there and runs, and only its bytes differ. Deleting it would make the test fail before it compares |
| `Dockerfile.devbox-real-binary-on-path` | `test_what_resolves_is_the_python_wrapper_not_a_real_binary` | The wrapper on `PATH` is overwritten |
| `Dockerfile.devbox-forge-dir-on-path` | `test_the_name_resolves_to_the_wrapper`, `test_the_real_binary_is_off_path` | The same bypass by a `PATH` entry, with no file changed |
| A real build with `--build-arg DEV_UID=1234` | `test_the_dev_account_has_the_default_uid_and_gid` | Only a build can show that the argument works |
| `Dockerfile.devbox-home-owned-by-a-stranger` | `test_the_home_directory_belongs_to_the_dev_account` | The build argument moves the account and its directory together, and leaves this test green |
| `Dockerfile.devbox-stale-exec-protocol` | The exec protocol's byte comparison | The second file that `scripts/sync-devbox-lib.sh` copies |
| `Dockerfile.devbox-no-exec-server` | `test_the_exec_server_is_installed_and_executable` and both start assertions | The supervisor runs and nothing listens |
| `Dockerfile.devbox-restart-respawns` | `test_a_restart_request_stops_the_supervisor` | The supervisor reads the restart status wrongly and starts the server again |
| `Dockerfile.devbox-workspace-present` | `test_the_image_has_no_workspace_directory` | An assertion that something is absent passes on any image that never had it |

The upgrade tier is proven with the Istota image without its forge programs. The control script removes what it built, so set `ISTOTA_KEEP_TEST_IMAGES=1` when you run it, then hand the image over. A clean run here is the failure:

```bash
ISTOTA_IMAGE_TAG=istota-test/no-forge:control uv run pytest -m image -n0 tests/image/test_upgrade.py
```

### `istota-stack`

`scripts/test-stack-negative-control.sh` breaks one property in a copy of `host/istota-stack` or `host/mac/istota-stack` and runs the default suite's tests of the script against the copy, through `ISTOTA_STACK_SCRIPT` or `ISTOTA_MAC_STACK_SCRIPT`. Most of the controls need neither Docker nor a VM. `no-drop` and `rollback` run against the image tier and need Docker.

| Name | Runs |
| --- | --- |
| none | `skip-verify` and `user-keyring`, the two checks of a release's signature |
| `bundle-skip-verify`, `images-skip-signature` | The checks on `update --bundle` and `update --images` |
| `rotation` | Four controls of the release key rotation: `rotation-without-to-signature`, `rotation-adopted-before-tag-verifies`, `rollback-without-object-pin`, `retired-key-trusted` |
| `setup-web` | Five controls of `istota-stack setup --web`, below |
| `mac-purge` | Nine controls of the Mac's `destroy --purge`, below |

A control in a group also runs alone, by its own name.

| Setup control | Breaks |
| --- | --- |
| `setup-unmarked` | Installs the draft without checking the `setup-done` marker |
| `setup-mint-in-staging` | Makes the code, certificate and key in the staging directory instead of root's own |
| `setup-no-lock` | Skips the setup lock, so `setup-code` says that no setup is running |
| `setup-no-restore` | Starts the stack after an abandoned `--force` run without putting the earlier setup back |
| `setup-server-in-foreground` | Runs the server in the foreground, so a signal waits for it to exit |

| Purge control | Breaks |
| --- | --- |
| `mac-purge-unmarked` | Deletes the recorded folder without checking for `.istota-workspace` |
| `mac-purge-default-folder` | Takes the default folder, so an instance that recorded none deletes `~/Istota` |
| `mac-purge-app-state`, `mac-purge-cli-state`, `mac-purge-cli-lima`, `mac-purge-legacy-state`, `mac-purge-lima-key` | Misses one other place where an install records the same folder or Keychain item |
| `mac-purge-own-lima-folder`, `mac-purge-own-lima-key` | Counts the VM being purged as another owner, so a purge deletes nothing |

### The VM

`scripts/test-vm-negative-control.sh` runs every control of the vm tier, or the one you name. Each belongs to one mode of the stack, and the script's header lists them. They use the VM and the images that `scripts/test-vm.sh` made, so run that first.

## Related

- [Testing](testing.md)
- [Add a deployment test](add-a-deployment-test.md)
- [The testbed and the test doubles](internals/testbed.md)
