# The testbed and the test doubles

`testbed/` starts the stacks that the [deployment tiers](../test-tiers.md) test against. This page describes its parts and the choices behind them, then the machinery of three things in the default suite and the upgrade tier: the prompt goldens, the Talk double and the upgrade harness. To write a test with them, follow [Add a deployment test](../add-a-deployment-test.md).

## What is in it

| Part | Does |
| --- | --- |
| `stack.py` | Starts and stops a compose stack, waits for its health checks and removes what an interrupted session left. `Stack` is what a scenario gets: `submit`, `script`, `exec`, `doctor`, `restart`, `logs`, `diagnostics` |
| `profiles.py` | What a scenario asks for: a shape, its services and any extra config |
| `services/` | What the daemon talks to: stubs and real servers behind one protocol |
| `httpstub.py` | The HTTP server under every stub, with the record of calls |
| `probe.py` | Reads the framework database of a running stack, or of a local file |
| `images.py` | Records the images a session builds, so that it can remove them |
| `compose/` | What a test stack changes in the shipped compose file |

It sits beside `src/` and not in `tests/` because it is no part of the application and other repositories are meant to use it. It has its own `pyproject.toml`, depends on `cryptography` alone and does not import pytest, so a failure is a raised `StackError`.

`stack.py` leaves a project alone if the process that owns it is still alive. Other sessions run stacks on the same machine.

## Two shapes

`smoke` and `full` use the same fixtures and the shipped `docker/docker-compose.yml`, and start through the shipped entrypoint from a `config.toml` that the testbed writes. Its base is held equal to what `istota setup` writes, by `tests/test_testbed_config.py`.

- **Lean** is the daemon with local storage. The web app and nginx start only for a profile that asks for them.
- **Full** adds `testbed/compose/nextcloud.yml`, a Nextcloud that `testbed/compose/provision-nc.sh` prepares, and connects Istota to it.

Each shape is one of the two storage modes, and that is on purpose. A change that ties Istota to Nextcloud by accident must fail somewhere, and the lean profiles are the only started stacks without one. There, `runtime.mount_liveness` reports `skip`, so a test of doctor on the lean stack names the checks it means and does not compare the whole list. The other two differences between the modes, the words the prompt uses for files and the skill menu, are held without a stack by the `base_nextcloud` and `base_local` goldens.

## Profiles

A test names one with `@pytest.mark.profile("forge")`. Without the marker it gets `base`. `StackPool` starts each profile once per session.

| Profile | Shape | Services |
| --- | --- | --- |
| `base` | lean | model |
| `group-memory` | lean | model, with web and nginx |
| `forge` | lean | model, gitlab, with the network sandbox off, and with it the credential broker |
| `forge-broker` | lean | model, gitlab, with both on, as setup leaves them |
| `forgejo` | lean | model, forgejo, with both on |
| `no-forge` | lean | model, gitlab, on an image without the forge programs |
| `network` | lean | model, gitlab-http (the forge over plain HTTP), tls, with the network sandbox on |
| `notify` | lean | model, ntfy |
| `feeds` | lean | model, feeds |
| `mail` | lean | model, mail |
| `signaling` | lean | model, signaling |
| `browser` | lean | model, signaling, with the shipped browser, web and nginx |
| `claude-code` | lean | model, with web and nginx, and the daemon on the `claude_code` brain with the image's own `claude` |
| `public-job` | lean | model, with `browser.enabled` set and no browser container |
| `plugins` | lean | model, with the plugins overlay and a plugin tree built before the start |
| `email` | lean | model, mail, ntfy, with `confirm_sender_match = "verify"` |
| `email-hold-all` | lean | The same, with every outgoing mail held for approval |
| `full` | full | model, nextcloud, mail, signaling, ntfy |

There are many lean profiles because a start is cheap, and one full profile because it is not.

## Services

Five members are required: `name`, `container_url` (the address from inside a container), `config()`, `reset()` and `close()`. A service adds the optional ones it needs:

| Member | Used by | For |
| --- | --- | --- |
| `compose_env()` | `mail`, `signaling`, `gitlab`, `forgejo` | Host paths, image tags and container secrets for the compose files. None reaches Istota's config |
| `container_state_paths` | `gitlab`, `forgejo` | Directories in the container that its tests dirty. They are deleted as root, so the list is checked: no `..`, no relative path, nothing at or under the database and config directories |
| `bind_stack(stack)` | `nextcloud`, `mail`, `signaling`, `forgejo` | Gives the service the stack it belongs to |
| `describe()` | most | What it adds to `Stack.diagnostics` |

The config of a stack is the base, then each service's fragment, then the profile's own. Two services that set the same key are refused.

`services.build()` has a branch for each service, because they are made in different ways. A test fails for a registered service without one.

Recording calls is not in the protocol. It belongs to `HttpStub`, because a mail server speaks IMAP and Nextcloud is asked through its own API, so one list of calls would mean something else for each.

`services/gitlab.py` is a stub and `services/forgejo.py` runs a real Forgejo. The stub covers the way from a task to a forge. The server covers what `tea` and a Forgejo make of each other, which a stub would answer as we read the API. Its accounts and tokens are made once per stack with the server's own command line, and `reset()` replaces the project.

`services/model_endpoint.py` serves scripted turns as an OpenAI-compatible provider and as Anthropic's Messages API. A stream without its last event looks like a task that failed for some other reason, so `tests/test_model_endpoint.py` checks the wire format in the default suite.

## What a test stack changes

`testbed/compose/testbed.yml` is the whole list of differences between a test stack and an operator's, each with its reason beside it. It is not a way to deploy. A new difference goes in that file and not in Python, so that it is reviewed:

- One image tag per checkout, built when the first stack starts.
- `host.docker.internal` as the name of the machine, on Docker Desktop and on Linux.
- The config directory that the testbed wrote, read-only at `/data/config`.
- An empty volume at `/mnt/shared`, because Docker Desktop refuses the shipped mount for a macOS path. The full shape puts the Nextcloud fixture's volume there.
- The shipped health check, asked more often.
- `ISTOTA_WEB_INSECURE_COOKIES=1`, because the tests sign in over plain HTTP.
- No fixed name for the browser container, so that two stacks can run.
- Both networks on small subnets from `172.16.0.0/16`, because Docker's own pool runs out at about fifteen stacks.

What is made at the start, such as ports and passwords, is in the environment file that the pool writes.

**The sandbox settings are the shipped ones.** The profiles, the capabilities, the read-only root and the private cgroup are in the `daemon` service of `docker/docker-compose.yml`, and no test overlay may touch them. `tests/test_container_security_profiles.py` holds that, and `tests/smoke/test_run_contract.py` checks them in a running stack.

## The email suite

It sends mail from every kind of sender through the deployed daemon, against a real mail server and a scripted model.

```bash
uv run pytest -m testbed -n0 tests/testbed/test_email_intake.py tests/testbed/test_email_prompt_push.py
uv run pytest -m smoke -n0 tests/smoke/test_email_*.py
uv run pytest -m full -n0 tests/full/test_email_rooms.py
```

The `testbed` files cover intake: who is asked, what is recorded or held, and who becomes a participant. The `smoke` files cover what needs a task to finish: replies and their recipients, the two approval gates, notes and pushes. There the host has no private room, so each note is a row behind the bell. The `full` file signs in to the web app and makes rooms, and covers what a note, a held draft and a thread room look like in them.

`tests/support/email_flow.py` has the shared steps. `send` puts a marker of the form `[e2e:<nonce>]` in the body, and `route` scripts the model's turns for the request that carries it. Turns are matched and not served in order, because a background poller could otherwise take one. `assert_outcome` checks eight properties of one mail and reports every mismatch together.

## The prompt goldens

`tests/test_prompt_golden.py` assembles a prompt for each case with `execute_task(..., dry_run=True)`, with no container and no model, and compares it with a file in `tests/golden/prompts/`. Each file has both halves under `===== SYSTEM =====` and `===== USER =====`. One file holds both, so that text which moves from one half to the other, or is in both, shows up in the diff. What this catches, and a test for one substring does not, is a layer that quietly stops being included.

Assembly really runs, so anything it calls is live. The fixture `_no_sockets` records and refuses every connection and fails the test at the end, because the callers swallow the error. If a new case trips it, turn the feature off in the case's config; do not mock it.

`ISTOTA_UPDATE_GOLDEN` takes affirmative and negative words and raises on anything else, so a leftover `ISTOTA_UPDATE_GOLDEN=0` does not turn every comparison into a rewrite.

Two things to know when you add a case:

- `custom_system_prompt` changes no golden. It belongs to the brain, not to the task's prompt, and is read after `dry_run` returns. A test asserts that.
- The test catalogue contains a `rooms` skill on purpose. The `Room:` line names `istota-skill rooms list` only where that skill is enabled, so without it every `room_*` golden would cover the shorter form. `tests/test_prompt_room_identity.py` covers that form.

## The Talk double

`FakeTalkClient` in `tests/support/talk_double.py` accepts a token if it is the Talk token of a room in the test's database, or is in `known_channels`. Otherwise it raises `UnknownTalkRoom` and records the call with `refused=True`. A mock accepts any string, and so cannot see code that sends the room's own token.

`plain_talk_room` and `promoted_room` in `tests/support/rooms.py` write the rows that the product writes, and `tests/test_support_rooms.py` compares every table. They return a `RoomShape` with `canonical`, `talk_ref`, `origin`, `name` and `diverges`. Neither makes a Talk room that somebody later opened in web chat.

`fake_talk` replaces the client factory wherever the daemon looks it up, and clears the two caches in front of it. `fake_talk_web` also replaces the `TalkClient` class, because the web process builds its clients itself, most of them with the user's own token. With `fake_talk` alone, a test of the web process reaches the real client. The test still points `webui.app._config` at a config with the same `db_path`, and stores a token for the user, since those paths do nothing without one.

Every construction returns the same object, so that `calls` covers an attempt and its retry. `constructions` has the credentials and timeouts, and `created_tokens` the rooms that were made. A new room is bound to nothing, so a post to it is refused until the product has written the binding.

A refused credential is not a wrong room, and the double keeps them apart. `bearer_rejections` maps a credential to the status the server answers with, and the key `None` is the bot's own account:

```python
async def test_a_401_forces_a_refresh_and_retries_once(fake_talk_web, room, ...):
    fake_talk_web.bearer_rejections["stale-at"] = 401
    ...
    assert [c.bearer_token for c in fake_talk_web.constructions] == ["stale-at", "fresh-at"]
    assert fake_talk_web.refusals == []          # A stale token is not a wrong room
```

The credential is checked first, as Nextcloud does it, so a call with a stale credential and a wrong room does not appear in `refusals`. Assert on `auth_failures` beside it.

The double has limits:

- One call at a time. Two calls in flight share one object, so `constructions` would interleave. A test that drives an endpoint which starts several needs an object for each.
- It accepts the token of a binding that no longer works in Talk.
- It has no `search_messages`.

`tests/test_web_talk_seams.py` drives it over the web process's clients.

## The upgrade harness

`tests/support/upgrade.py` captures the `config.toml` and the schema of an older release. `scripts/test-upgrade.sh` finds it by path, which is why it is not in `testbed/`.

A release up to the one that made the config an input wrote it at each start, so the harness runs that release's entrypoint against a small Nextcloud stub. For a later release it runs that release's own `istota setup --yes`. One thing differs from a real install: setup runs without `--vm-dir` and so writes the credentials into `config.toml`, where an installed stack has them in `secrets/`.

`require_the_anchor_predates` in `tests/image/test_upgrade.py` decides whether a test of one change applies to the release it starts from.

`TestGroupBriefingsUpgrade` runs a whole change through separate image processes: it seeds the oldest release's schema with schedules and shared content, migrates, publishes with some failed deliveries, restarts, retries and rolls back. Mail is replaced where it leaves for the provider, and no model runs.
