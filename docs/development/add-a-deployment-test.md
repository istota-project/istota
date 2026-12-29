# Add a deployment test

This guide shows you how to test a feature against a running stack: choose the stack, add what it talks to, write the scenario, and prove that it can fail. You need Docker. [Test tiers](test-tiers.md) has the commands and when each tier runs, and [The testbed and the test doubles](internals/testbed.md) has how the machinery works.

A default test is cheaper and easier to debug. Add a deployment test for what only the deployed thing can show: what a container sees, what the entrypoint writes, or what reaches another program over the network.

## Choose the stack

Ask what the feature needs in order to run as it does in production. Where two stacks would do, take the cheaper one.

| Subject | Tier | Why |
| --- | --- | --- |
| The forge programs | `smoke` | A forge is HTTP and git over HTTP, and a stub speaks both. What `tea` does on a Forgejo is tested on a real one |
| ntfy | `smoke` | One request with headers. A stub records them better than a server would |
| Feeds | `smoke` | Documents over HTTP, and the conditional requests a stub can answer on purpose |
| What a sandboxed task can see | `smoke` | The cheapest stack with the shipped sandbox |
| Email on the wire | `testbed` | A mail server alone, with no Istota container |
| Email as deployed | `smoke` | Mail without attachments needs no Nextcloud |
| Email notes, drafts and thread rooms in the web app | `full` | The user makes the private room in the web app, and the test signs in to it |
| Email attachments | `full` | Only there can the test read the file back out of Nextcloud |
| Talk, files, shares, Nextcloud notifications | `full` | The client asks the server what it can do, and a stub that answers wrongly is worse than no test |
| The first start | `full` | The entrypoint and the Nextcloud provisioning are what is tested |

A test of one image, with no stack, belongs in `tests/image/`. A test of the machine the stack runs on belongs in `tests/vm/`.

## Choose a profile

A profile names a stack, the services that run beside it and any extra config. Each one starts once per session and its tests share it. [The table of profiles](internals/testbed.md#profiles) lists them, and `testbed/profiles.py` defines them.

1. Use an existing profile if its services and config are the ones you need.
2. On the lean stack, add a profile if they are not. A start takes about thirty seconds, and a stack with everything on would have the daemon polling mail, feeds and Talk during tests of something else. Define it in `testbed/profiles.py` and add it to `ALL`.
3. On the full stack, use the `full` profile and add to it. A second one would be a second start of six containers.

Keep Nextcloud out of the lean profiles, a stub of it included. They are the only started stacks with local storage.

## Add a service

Skip this if the feature talks to nothing new. A service is anything the daemon talks to that is not the daemon, whether it is a real server or a stub that we wrote.

1. **Decide between a real server and a stub.** Run the real server if the client negotiates with it, as with Nextcloud and mail. A stub is right where the assertion is about what was sent, or where the real client programs drive it, as `glab` and `git` drive the forge stub.
2. **Write it in `testbed/services/`.** Give it `name`, `container_url`, `config()`, `reset()` and `close()`. A stub over HTTP starts from `HttpStub` in `testbed/httpstub.py`, which records the calls. [The members of a service](internals/testbed.md#services) lists the optional ones. Use the standard library: `testbed/` depends on `cryptography` and nothing else.
3. **Return config keys that Istota reads.** `config()` gives a fragment of `config.toml`. Istota only warns about an unknown key, so a misspelled one would start a stack that ignores your setting. `tests/test_testbed_services.py` loads every fragment and refuses that warning. Some services have no key, because the daemon finds them through a user's own data: ntfy through a stored secret, a feed through a row. Return an empty fragment, say why in the docstring, and let the scenario point the daemon at the stub, as in [Write the scenario](#write-the-scenario).
4. **Give a stub a credential to expect.** The compose tiers listen on every interface so that a container can reach the stub, which is an open port on a shared network. `HttpStub.start` refuses to listen off loopback without one. The test that searches the model's transcript for secrets also takes the value from there.
5. **Make `reset()` cheap and complete.** It runs before each test, so that a failed test leaves its state to look at. What the daemon writes inside the container for your service goes in `container_state_paths`.
6. **Register it.** Add the factory to `REGISTRY`, a branch to `services.build()`, the name to `HOST_STUBS` or `ATTACHED`, and the service to a profile. Add a new module to `only-include` in `testbed/pyproject.toml`: if you forget it, everything works here and only an installed copy lacks the file.
7. **Start the container of a real server.** Its factory starts nothing, so the profile has to. `compose_overlays` names a compose file that adds the server, and `compose_profiles` switches on a service that the shipped compose file already has. The profile for mail:

    ```python
    MAIL = Profile(
        "mail",
        services=("model", "mail"),
        config={**MAIL_CONFIG, "mail_accounts": {"private_hosts": ["mail"]}},
        compose_overlays=(MAIL_OVERLAY,),
    )
    ```

    `SIGNALING` has `compose_profiles=("signaling",)` in that place. Without either, the config names a host that nothing answers on. What the compose file needs, such as a certificate's path or an image tag, comes from the service's `compose_env()`.
8. **Run the checks:** `uv run pytest tests/test_testbed_services.py tests/test_testbed_config.py -q --no-header`.

## Write the scenario

1. Put the file in `tests/smoke/` or `tests/full/`. The scenario names its stack with a marker and imports nothing from `testbed`:

    ```python
    @pytest.mark.profile("forge")
    @pytest.mark.script([{"text": "on it"}, {"bash": "git status"}])
    def test_the_thing(stack):
        task_id = stack.submit("do the thing")
        task = stack.probe.wait_for_task(status="completed", task_id=task_id)
        assert task["status"] == "completed", stack.diagnostics(task)
    ```

2. Say what the model answers, turn by turn, with `@pytest.mark.script`. Without it, the model gives one plain answer. If the script needs a value that is made while the test runs, call `stack.script(...)` in the test.
3. If the service's `config()` is empty, point the daemon at the stub before you submit. Run Istota's own command in the container, with the service's `container_url`:

    ```python
    service = stack.service("ntfy")
    result = stack.exec([
        "uv", "run", "istota", "-c", "/data/config/config.toml",
        "secret", "ensure", "-u", "testuser",
        "--service", "ntfy", "--key", "server_url", "--value", service.container_url,
    ])
    assert result.returncode == 0, result.stderr
    ```

    `tests/smoke/test_notify_e2e.py` sets the topic and the token in the same way, and `tests/smoke/test_feeds_e2e.py` adds a feed.
4. Wait for your own task. Pass `task_id`, `conversation_token`, `id_above` or `talk_token` to `wait_for_task`, never only `user_id`: the scheduler queues work of its own for the same user. The call returns as soon as the task ends in any way, so check the status.
5. To assert that something did not happen, use `stack.mark` and a column that identifies your scenario. The stack is shared, so an earlier test's rows are still there, and a background job can add one during yours. `Probe.rows_above` refuses to run without a filter:

    ```python
    rows = stack.probe.rows_above("sent_emails", stack.mark, to_addr="stranger@example.com")
    assert rows == []
    ```

    `source_type`, `conversation_token` and `to_addr` are the usual columns.
6. If the test is about the start itself, ask for a stack of its own with `@pytest.mark.profile("full", fresh=True)`. That starts six containers for one test. Where a whole file needs it, make one module fixture that calls `stacks.get(profiles.FULL, fresh=True)`, as `tests/full/test_provisioning.py` does.

## Run it

```bash
uv run pytest -m smoke -n0 -x tests/smoke/test_your_file.py
```

The session prints how long each profile waited for each service.

If it fails, read the output of `stack.diagnostics(task)` first. It has the task's row, the daemon's log and what each service saw. `stack.logs(tail=…)` has the log alone. Three failures come from the harness and not from your code:

- `pytest.fail` from the `stack` fixture means that work from an earlier test did not end. Look at the list of task ids.
- A `TimeoutError` from `Stack.script` counts the model turns that something else took before your scenario began.
- A `StackError` that names a conflicting variable means that your shell exports something that would override the stack, such as `ISTOTA_BRAIN_KIND`. Unset it.

You cannot keep a lean stack to look at afterwards: the next session removes what an ended one left. `ISTOTA_TESTBED_KEEP` works on the full stack only, keeps its volumes and not its containers, and `tests/full/` refuses to run with it.

## Prove that it can fail

Break the thing your test is about and run the test again. If it still passes, it asserts nothing.

For a property of an image or of the run contract, keep the break as a control: a Dockerfile in `docker/test/` or an overlay that breaks one thing, and an entry in the [control script](test-tiers.md#negative-controls) of the tier that names the exact test it must turn red. The exit status is not enough, because a test can fail for another reason before it reaches its assertion. Where you can, name a second test that must stay green, to show that the stack started.

## Related

- [Test tiers](test-tiers.md)
- [The testbed and the test doubles](internals/testbed.md)
