# Testing

The Python tests are in `tests/` and use pytest with pytest-asyncio. The frontend has its own vitest suite in `web/`. This guide shows you which tests to run for a change, how to run them, and what to use when you write one.

Almost all of the tests assert against Python objects on the developer's own machine. They cannot see what runs in production: a built image, a rendered `config.toml`, a `PATH`, a bubblewrap namespace. The [deployment tiers](test-tiers.md) cover that, and none of them runs unless you ask for it.

## Choose what to run

| When | Run |
| --- | --- |
| While you edit, and only Python changed, in a checkout that has run it before | `scripts/qt` |
| While you edit, and anything else changed (a Svelte file, a shell script, `schema.sql`, Ansible, a fixture), or in a new worktree | The test files that cover the change, by name |
| To close a Python change | The test files that cover it, by name, `ruff` and `mypy` |
| To close a frontend change | The [checks for `web/`](#the-frontend-suite), with vitest scoped to the route you touched |
| When a change touches the sandbox, a proxy, a migration, the image or the machine it runs on | Also the [tier that covers it](test-tiers.md#when-to-run-each-tier) |
| When somebody asks for the full suite | `scripts/qtest uv run pytest` |

A change does not close on the full suite, which takes about twelve minutes on a 12-core machine. The Verification section of `AGENTS.md` is the rule, and it wins over this page.

## What to install

```bash
uv sync --extra test
```

The `test` extra is every feature except the two with heavy machine learning packages, `memory-search` (onnxruntime, tokenizers) and `whisper` (transcribe-cpp). It takes about 390 MB, against about 570 MB for `uv sync --all-extras`. Use it wherever there is one environment per worktree or container. Use `--all-extras` on a machine you keep, if you want to run the `ml` tests or try those features by hand. The `test` extra is not a way to install the bot.

A bare `uv sync` leaves out what the suite needs, such as `fastapi` and `click`, and pytest then reports several hundred collection errors. That looks like a serious regression in your change. When a run comes back with hundreds of failures, read one traceback before you look at the diff.

Two rules keep the small install working, and `tests/test_lean_install.py` holds both:

- **A dependency that only tests use goes in the `dev` group, never in an extra.** Otherwise it can arrive by way of another package, work on a full install and be missing from a small one.
- **No test imports a heavy package at module scope.** A marker is applied during collection, and a failing module import stops the collection, so the `ml` marker cannot skip it.

## Running tests

```bash
uv run pytest tests/test_doctor.py -q --no-header       # Name the files that cover the change
ruff check --output-format concise src tests testbed docker/browser docker/devbox docker/istota scripts
uv run mypy
```

Chain them in one shell command, and use `-x` while you iterate. Leave `-x` out of the run you report. Do not read the result through a pipe unless `pipefail` is on: a pipeline returns the status of its last command, so `pytest | tail` succeeds when the tests fail.

`addopts` in `pyproject.toml` sets `-n auto`, so the tests run in parallel under pytest-xdist and must not depend on their order. `--maxschedchunk 50` beside it is the most tests a worker is handed at once. Without it one worker can get most of a slow file, and the run waits for it. The output of `-v` is only readable with `-n0`.

For coverage, add the plugin for one command. It is in no extra:

```bash
uv run --with pytest-cov pytest tests/test_doctor.py --cov=istota --cov-report=term-missing
```

`ruff check` is the lint. Do not run `ruff format`: the tree is formatted by hand, and a reformat would rewrite most of its files.

`mypy` checks types in the packages that `[tool.mypy]` in `pyproject.toml` lists, `sandbox/`, `credentials/` and `rooms/` among them. Run it without a path. It takes a few seconds, and less than one when nothing changed. Narrow a value that can be `None` with an ordinary check that handles it. Where you have to suppress an error, name its code, as in `# type: ignore[arg-type]`.

### Run only what your edit affects

```bash
scripts/qt                     # The tests that your change affects
scripts/qt tests/test_db.py    # The same, within one file
scripts/qt --par               # The same, in parallel
scripts/qt --full              # The whole suite, which also refreshes the data
```

`scripts/qt` uses pytest-testmon, which records the source lines that each test executed. An ordinary Python edit reruns a handful of tests, and a change that affects none ends at once with exit code 0.

Do not work out the affected tests by reading the code. A test depends on a function through a chain of calls, and nothing in its text need name the function. For one change to `shell_argv()` in `sandbox/shell_exec.py`, the test file of the same name held 12 of the 101 tests that execute it. A search of `tests/` for `shell_exec` picked three more files and found no further test. It missed the scheduler, heartbeat and Bash tool tests, which are the callers that depend on it.

Know these limits:

- **It becomes the full suite without a recording.** The recording is `.testmondata`, which git ignores and each worktree keeps for itself. Without it, the first `scripts/qt` runs everything to make it. Delete the file to force a new recording.
- **It becomes the full suite after a change that is not Python.** Testmon cannot see into a subprocess, and many tests run a shell script, git or a rendered template. A changed `.md`, `.rst`, `.txt`, `.gitignore` or `LICENSE` does not count.
- **Never run `--testmon` yourself.** Testmon stops selecting when it sees a `-m` expression, and `addopts` always has one. The run looks selective and executes everything. `scripts/qt` clears `addopts` and leaves the same tiers out through `ISTOTA_DESELECT_TIERS=1`.
- **A change to something central selects most of the suite.** For `db.py`, use `--par`.
- **If testmon itself aborts the session,** `scripts/qt` moves the recording to `.testmondata.aborted` and runs the suite without testmon.

A test that reads source text executes none of the lines it reads, so testmon cannot select it. Read the source with `source_of` from `tests/support/drift.py`, not with `inspect.getsource`: it reports the lines to testmon. `tests/test_drift_selection.py` refuses a raw `inspect.getsource`. A guard that reads files from disk, such as one that walks `src/`, is not selected by any means, so run it by name.

### Run a whole suite

```bash
scripts/qtest uv run pytest
```

Both suites start one worker per core. Two of them at once, in two worktrees, fail on timeouts that have nothing to do with the code. `scripts/qtest` starts a run when the machine has enough free workers for it, and makes the others wait in the order they came. A run claims the number its `-n` or `--maxWorkers` gives, so several `-n 3` runs can go at once. Without a number it claims the whole machine, and starts once three quarters of it is free. A script always does, unless you say what it needs: `QTEST_NEED=3 scripts/qtest bash close.sh`. A single test file, `ruff`, `svelte-check` and `format:check` can run without it.

It ends with one line on stderr, so the result is clear even if stdout went through a pipe: `PASS`, `FAIL`, `KILLED-SIGKILL` or `NO-SLOT`, with the exit code, the time and the command. The exit code is that of the command, with two exceptions: 75 means that its turn did not come and the command did not run, and 2 is a usage error.

| Variable | Default | Effect |
| --- | --- | --- |
| `QTEST_NEED` | read from the command | Workers this run claims |
| `QTEST_WORKERS` | the CPU count | Workers the machine has |
| `QTEST_TIMEOUT` | `1800` | Seconds to wait for a turn |
| `QTEST_LOCK_DIR` | `qtest` under `$XDG_CACHE_HOME`, or `~/.cache/qtest` | Where the locks are. It is outside the repository because all worktrees share the machine |
| `QTEST_DISABLE` | unset | `1` runs the command without waiting |

### Test several branches at once

When several branches are fixed at the same time, run only the test files that cover each change on its own branch. Then merge the finished branches into one integration branch and run the wide set there once: the slow files they share, the docs-site build and the `web/` checks. Run a test that fails there on each branch alone, to find the branch that broke it.

### Run a deployment tier

Nine markers are left out of every ordinary run. [Test tiers](test-tiers.md) has what each needs, what it covers and its command. If you cannot run the tier that covers your change, say so in the merge request, name the tier, and ask for the run before the merge.

### Check the lock files for known advisories

```bash
python3 scripts/check-advisories.py
```

This asks PyPI and npm for the published security advisories of every package in `uv.lock`, `docker/browser/requirements.txt` and the three `package-lock.json` files. It needs `npm`, the network and about half a minute. Run it when you change one of those files. It also runs before a release, which an advisory stops, and once a week on GitHub.

| Exit code | Meaning |
| --- | --- |
| 0 | Nothing beyond the accepted advisories |
| 1 | A lock file or the list of accepted advisories cannot be read, or the script failed |
| 3 | An advisory that is not accepted, or an accepted one past its date |
| 4 | Something could not be checked, and nothing was found in the rest |

Update the package where you can. If an advisory has to stay for now, add it to `scripts/accepted-advisories.toml` with the reason and a date to look at it again. The entry applies to every lock file that has the package.

## The frontend suite

`web/` is checked separately from Python. A change to one half needs only the checks of that half. Install with `npm ci` in `web/` first.

```bash
npm --prefix web run lint:design   # Design language: raw colours, tokens
npm --prefix web run check         # svelte-check
npm --prefix web run test -- --run src/routes/<area>/   # vitest, for the route you touched
npm --prefix web run format:check  # prettier
```

The whole vitest run is `scripts/qtest npm --prefix web run test`. Like the full Python suite, it runs only when somebody asks for it.

## Test patterns

- **Real SQLite.** Do not mock the database. The `db_path` fixture makes a real one from `schema.sql` under `tmp_path`, which finds the SQL errors that a mock hides.
- **Mocks only at the edge.** Use `unittest.mock` for HTTP calls, subprocesses and files outside the test directory. Talk is the exception and has a double of its own, below.
- **`write_stub` for a program on `PATH`.** Write a stand-in for `docker` or `systemctl` with `write_stub` from `tests/support/host_stubs.py`, not with `write_text` and `chmod`. macOS scans every new executable file the first time it runs, about five a second for the whole machine, and `write_stub` reuses one that was scanned already.
- **Classes group scenarios.** Tests of one behaviour share a class.
- **A guard is proven red.** Show that a new check fails when the thing it checks for is broken, and make a check that reads source or tables fail when it finds nothing to read.

### Rooms and Talk

A room is one conversation bound to several surfaces. In a room that began on Talk, the room's own token and its Talk token are the same string. In a room made in web chat and later promoted to Talk, they differ. Code that sends the room's token to Talk works in the first and gets a 404 in the second, so a test of delivery needs both.

```python
from .support.rooms import plain_talk_room, promoted_room

room = plain_talk_room(conn, "testuser")     # canonical == talk_ref
room = promoted_room(conn, "testuser")       # canonical is 'web-…', talk_ref is not
```

What the test claims decides which one to use:

- It asserts where something landed: parametrize over both.
- It is about content or order: use a plain room.
- It needs a room on two surfaces to exist at all, such as a test of the copy between them: use a promoted room.

Use the `fake_talk` fixture for the Talk client, and `fake_talk_web` where the code under test is in the web process. The double refuses a token that Nextcloud would refuse. Product code catches that error as it catches a real 404, so assert on `calls`, and assert `refusals == []` beside every count. A test that only reaches the end of the function proves nothing.

A channel that is bound to no room and is still right, such as an alerts channel, goes in `known_channels`. `strict=False` accepts every token and takes the guard away, so it needs its reason on the line. [The testbed and the test doubles](internals/testbed.md#the-talk-double) has how the double works and what it cannot model.

### Prompt goldens

`tests/test_prompt_golden.py` compares assembled prompts with the files in `tests/golden/prompts/`. When you change a prompt on purpose, rewrite them and review the diff like code:

```bash
uv run env ISTOTA_UPDATE_GOLDEN=1 pytest tests/test_prompt_golden.py -n0
```

Keep `env` inside `uv run`, and keep `-n0`. On a machine where `uv` runs in a devbox, a variable set in front of the command does not reach it, and the run compares instead of rewriting. In parallel, the check for unused files can run before the files are written.

## Shared fixtures (`conftest.py`)

| Fixture | Gives |
| --- | --- |
| `db_path` | A SQLite database made from `schema.sql` |
| `db_conn` | A connection to it |
| `make_task` | A factory for tasks |
| `make_config` | A factory for `Config` objects |
| `make_user_config` | A factory for `UserConfig` objects |
| `fake_talk` | The Talk double, behind every place the daemon gets its client |
| `fake_talk_web` | The same double, also behind the clients that the web process builds |

Some fixtures apply to every test. They remove credentials and settings from the environment, refuse lookups over the network, put a `claude` that refuses to run first on `PATH`, and reset what one process keeps between tests, such as the event loop, the pooled HTTP client and the warnings that print once.

So a test never starts your own Claude Code, except in the `live` tier. A test that needs an answer from the model patches the completer or puts its own `claude` ahead of the refusing one.

## Testing skills

Keep the bundled skills out of a loader test by giving it an empty bundled directory:

```python
index = load_skill_index(skills_dir, bundled_dir=_empty_bundled(tmp_path))
```

In an executor test, set `bundled_skills_dir` on the `Config` to an empty directory.

## TDD workflow

1. Read the existing tests for the module.
2. Write failing tests for the normal case, the edge cases and the errors. Run them, and check that they fail for the reason you expect.
3. Write the code, and run the affected tests until they pass.
4. Close the change as [Choose what to run](#choose-what-to-run) says, and commit.

## Related

- [Test tiers](test-tiers.md)
- [Add a deployment test](add-a-deployment-test.md)
- [The testbed and the test doubles](internals/testbed.md)
