# Brain

A brain runs the model. `src/istota/brain/` is the seam between the executor, which composes the prompt, the environment and the sandbox, and the model itself. The executor hands a `BrainRequest` to a brain and gets a `BrainResult`. A brain owns the call, the parsing of the stream and the retries of the provider's errors. Memory, skills, context, the sandbox, deferred writes and the check of the answer stay in the executor and the scheduler. Choosing a brain as an operator is in [About models and brains](../../explanation/models-and-brains.md).

The prompt has three parts. `prompt` is the task material and becomes the model's user turn. `composed_system_prompt_path` names a file with Istota's own standing instructions and is sent with system authority. `custom_system_prompt_path` is the operator's own file. They are separate because a brain may compact its message history, and the instructions that define the assistant must survive that. A brain never drops a composed path it was given. Direct callers without tools pass none.

Two brains ship behind one protocol: `ClaudeCodeBrain`, the default, which runs `claude -p` as a subprocess, and `NativeBrain`, Istota's own agent loop in the daemon. `make_brain` selects on `config.brain.kind`; the kinds are `config.BRAIN_KINDS = ("claude_code", "native")`, which `brain.KNOWN_BRAIN_KINDS` is built from, and an unknown kind raises `ValueError` at startup.

## Layout

```
brain/
├── __init__.py     # Brain Protocol re-exports + make_brain factory
├── _types.py       # BrainRequest, BrainResult, BrainConfig, Brain Protocol
├── _events.py      # StreamEvent types + Claude Code stream-json parser
├── _aliases.py     # CANONICAL_ROLES, EFFORT_LEVELS, split_effort, is_portable_alias
├── _roles.py       # Operator alias overrides, parsed into an immutable AliasTable
├── _resolve.py     # resolve_selection (alias, ref, bare id, pattern), the
│                   # enabled set, clamp_effort
├── _fallback.py    # Shared availability breaker: trigger/cooldown state consulted
│                   # by the fallback rerun and by the sleep cycle
├── _postures.py    # What each automatic task does when the primary brain is down
├── claude_code.py  # ClaudeCodeBrain: wraps the `claude` CLI subprocess;
│                   # its resolver methods delegate to _resolve for `anthropic`
├── native.py       # NativeBrain: drives Istota's in-process agent loop
├── _tool_harness.py    # The tool-server start both brains share, and the CLI's
│                       # tool harness
├── _web_fetch_mcp.py   # The harness's second MCP server, `istota_web`: the
│                       # daemon-side WebFetch for the CLI, a child of the harness
├── _cli_config_dir.py  # A fresh CLAUDE_CONFIG_DIR per harness run
├── _cli_input.py       # The writer that owns the CLI's stdin on a harness run
└── _steering.py        # `!steer` notes as both brains read them: the feed that
                        # can hand them out again, and their wording
```

The native loop's machinery lives in sibling packages: `llm/` (providers, the model catalogue and its discovery, and the two clients: OpenAI-compatible, and Anthropic's Messages API), `agent/` (the generic tool-use loop and its events), and `session/` (compaction, retry, results, transcripts, and the tool implementations with their `ToolDispatcher` under `session/tools/`, which the tool server runs for both brains). How providers, the catalogue and selection fit together for an operator is in [Models and providers](../../reference/models.md).

## Brain protocol

```python
class Brain(Protocol):
    model_namespace: str        # "anthropic" | "openai_compat" — the key operator
                                # alias overrides are resolved under

    def execute(self, req: BrainRequest) -> BrainResult: ...

    @property
    def supports_steering(self) -> bool: ...   # can take a mid-run user turn (`!steer`)
    @property
    def default_model(self) -> str: ...        # this brain's own configured default
    @property
    def default_effort(self) -> str: ...
    def with_defaults(self, req: BrainRequest) -> BrainRequest: ...

    def resolve_alias(self, alias: str) -> tuple[str | None, str | None] | None: ...
    def resolve_model_name(self, name: str | None) -> str: ...
    def effective_default_model(self) -> str: ...
    def is_valid_model_reference(self, name: str) -> bool: ...
    def list_aliases(self) -> list[tuple[str, str | None, str | None]]: ...
    def validate_alias_override(self, name: str, target: str) -> list[str]: ...
```

`default_model` and `default_effort` come from the brain's own config block (`[brain.claude_code]` or `[brain.native]`); empty means the backend's own default. `with_defaults` fills them into a request that pinned none. Each brain applies it inside `execute`, and the executor applies it before `execute` too, so the model and effort it records are the ones that ran.

Each brain owns its model namespace. Nothing reads a brain module's tables: callers go through `make_brain(config.brain)` and call these methods. `resolve_alias` returns `(model_id, effort)` or `None`; `resolve_model_name` collapses any name to a canonical ID; `list_aliases` exposes the merged table for `!models`; `validate_alias_override` returns human-readable warnings for an operator alias override at config-load time. They never fail the load.

`supports_steering` gates the `!steer` control channel: the brain must be able to take an additional user turn while it runs. Both can. NativeBrain adds a note at its next loop boundary, and ClaudeCodeBrain [writes it to the CLI's stdin](#steering). The executor supplies `poll_steers` only to steering-capable brains; the scheduler drops undrained steers at task finalization.

`poll_steers` is a `SteerFeed` (`brain/_steering.py`). Claiming a note marks its row consumed, but a run can start again from the original prompt, in a retry inside the brain or on the fallback brain. The feed remembers what it handed out, and `rewind()` hands all of it out again to the new run. ClaudeCodeBrain rewinds each time it starts a CLI, and the executor before it runs the fallback brain.

Each brain records a note where the model got it: a `steer` entry in the execution trace, and one `steer` task event. A restarted run writes the entry into its own trace again and does not send the event again (`SteerFeed.reached_model`). The web client draws both as a block of their own in the turn, outside the activity list. They are no part of the answer.

## Model identity

A model is a record in one catalogue (`llm/catalog.py`, a `Catalogue` snapshot), named by a qualified reference `provider/id`: `anthropic/<id>`, `openrouter/<vendor>/<model>`, or an operator provider's own. The catalogue is layered, highest first: `[models.overrides]`, a provider's declared `models`, each provider's discovered list (`llm/discovery.py`, fetched by the scheduler and read from a cache), the shipped Anthropic file (`llm/data/anthropic.json`), and a conservative default for a model nothing knows. No Python constant, example config or document names a current model id; the shipped file is regenerated by `scripts/update-anthropic-catalog.py`, and `tests/test_model_id_docs.py` keeps a current id out of the documents.

Effort is a `:effort` suffix on any selection: `split_effort(raw)` (in `brain/_aliases.py`) peels a trailing `:<effort>` in `low|medium|high|xhigh|max` (`opus:high`, `smart:low`), and only a known level, so an OpenRouter id with a colon (`:free`) stays whole.

**Resolution** is one function, `brain/_resolve.resolve_selection`, used by every surface. In order: an alias (an operator override from `[models.aliases]`, then `default`, the tiers `fast`/`general`/`smart`/`classifier`, and the family shortcuts `opus`/`sonnet`/`haiku`); the exact id at the brain's own provider (`anthropic` for the CLI brains, `[brain.native] provider` for native), so a stored bare id keeps running where it ran; a qualified ref whose first segment is a configured provider; a bare id across providers, refused as ambiguous with the candidates listed; a pattern, accepted only from the chat commands. The tiers name families in code (fast = haiku, general = sonnet, smart = opus; classifier follows fast), and a family is the newest current `anthropic` model of that family in the live catalogue, so a model Anthropic's own list reports reaches the tiers without an istota release. On native an unremapped tier means the room's provider's default model. The result carries the ref, the model record, the requested effort and how it was found; a refusal carries a code (`unknown`, `ambiguous`, `model_not_runnable`, `model_not_enabled`, `no_tools`, `provider_admin_only`).

Operator alias overrides are **per-provider** (`brain/_roles.py`): an override is stored `name -> key -> RoleTarget(model, effort)`, the key a provider id (`anthropic` for the CLI brains, any other for a native room on that provider), the older `"openai_compat"` namespace (read as native's default provider) or the reserved `"*"` for a value with no provider. `brain._resolve.alias_keys` says which keys a brain on a provider reads, so a value written for one provider never reaches another provider's wire. A table with `effort` and no `model` changes only the effort. `parse_alias_overrides` builds an immutable `AliasTable` without touching process state, which is how `istota apply --check` judges a proposed table.

The resolver is strict and the brains stay lenient: `ClaudeCodeBrain` still passes a Claude-shaped id the catalogue does not list (a dated id, a model newer than the file), and `NativeBrain` passes any id through. Doctor's `models.catalogue` reports the strict answer for every configured model field.

**Selections are stored, then resolved per task.** A room's or a job's model is stored as the alias or the id the person picked, with the provider in a column of its own (`rooms.provider`, `scheduled_jobs.provider`; NULL is the brain's default provider). A task copies both when it is created (`record_inbound`, the scheduler's job queueing), resolves the model within that provider only and writes the id to `tasks.model`; retries and subtasks keep the provider. The executor binds the native brain to the task's provider (`NativeBrain.bound_to`), so no provider is ever read out of a model string for a task. A tier bump therefore reaches every room pinned to a tier on its next task, and a room pinned to an exact model stays on it.

**Effort is clamped where it is sent.** Each brain clamps at its own execute seam, after filling its default (`brain._resolve.clamp_effort_level` over the model's record), not in the executor: only there are the model and a defaulted effort both known, and the fallback rerun resolves them again for the other brain. The requested level is what is stored; the clamped one is what reaches the wire and `effort_used`, and an `effort` trace entry records both when they differ. A model without reasoning gets no effort; `xhigh` and `max` are offered only where the model's `effort_map` names them; an unsupported level moves up to the nearest supported one first, then down.

## BrainRequest

The dataclass the executor populates per task. The brain treats it as immutable input.

| Field | Notes |
|---|---|
| `prompt` | The user half: memory, facts, playbooks, conversation, request, attachments. Compaction may summarize it |
| `allowed_tools` | From [`executor.build_allowed_tools()`](executor.md#security-functions). NativeBrain filters its tool set by them, and ClaudeCodeBrain's harness offers the granted ones from the tool server, except WebSearch, which stays a CLI built-in and runs on Anthropic's side. An empty list means a run without tools, with no harness, such as the sleep cycle |
| `cwd` | Subprocess working directory (`config.temp_dir`) |
| `env` | Per-task env (already credential-stripped if the skill proxy is enabled). It does not carry the `claude` CLI's credential: on the harness the CLI gets its own env from `HarnessSpec.cli_env`, and this one goes to the tool server. The exception is a tool-less task such as a personal briefing, whose text-only CLI runs on this env, so it is `build_harness_cli_env`; no tool server starts and nothing runs below the CLI |
| `timeout_seconds` | `config.scheduler.task_timeout_minutes * 60` |
| `model` | The task's pin (`tasks.model`, a resolved ref or the selection as written), or empty; the brain fills its own default |
| `effort` | The task's requested effort, or empty; the brain fills its default and clamps it to the model |
| `custom_system_prompt_path` | The operator's own system-prompt file. Optional: a configured path that no longer exists is omitted rather than failing the attempt. `ClaudeCodeBrain` passes it as `--system-prompt-file`, which replaces the CLI's default harness prompt; `NativeBrain` appends it after its built-in coding block. |
| `composed_system_prompt_path` | Istota's own composed standing instructions, written per task to `system_prompt.txt` in the task's daemon-owned control directory. Required when set: a brain fails the attempt rather than running without it. Absolute, because the two backends resolve it in different working directories. `None` for every direct text-only caller. |
| `cli_settings_path` | The `claude` CLI's settings document (`cli_settings.json`), written by the executor into the control directory and passed as `--settings`. Required once set; NativeBrain ignores it, and it is carried so a reroute onto the CLI brain keeps it |
| `streaming` | True when the executor wants per-event progress callbacks |
| `on_progress` | Per-event callback receiving `StreamEvent`s (the brain handles filtering) |
| `cancel_check` | Polled between events; True → kill subprocess, return `cancelled` |
| `poll_steers` | A `SteerFeed` of `!steer` notes, read while the task runs, each given to the model as a user turn. Supplied only to brains whose `supports_steering` is True. ClaudeCodeBrain reads it only on a run with tools |
| `on_pid` | Called once with subprocess PID immediately after spawn |
| `task_cgroup` | The task's cgroup v2 directory, already created with its limits, or `None` where there is no delegated subtree. A brain that spawns a subprocess places it there before it execs |
| `tool_server_wrap` | Closure that wraps the tool server's command with bubblewrap (the NATIVE profile); the brain stays sandbox-agnostic. One wrap for both brains, since both run their tools in the same tool server |
| `harness` | `HarnessSpec` for a `claude_code` request with tools: the CLI's whole env, the harness root, and the WebFetch policy the harness offers. `None` on a text-only request; ClaudeCodeBrain refuses a tool grant without one |
| `result_file` | claude_code-specific fallback file path |
| `advisor` | Advisor-model config: a stronger model the cheap default can consult at moments the advisor tool picks. Anthropic-namespace brains only; skipped when the task pins its own model |
| `fs_read_roots` / `fs_write_roots` | Filesystem roots the tool server's file tools may read from and write to, on either brain. Under bwrap they are the error-message layer above the namespace; without it they are the only confinement |
| `fs_write_denied_roots` | Read-only carve-outs the write roots cannot express. Up to two entries: the task's control directory, which holds the composed standing instructions the row above names and every other per-task file the daemon writes, on every shape; plus its `.developer` directory, which holds the scripts that fetch its own credentials, on a confined one. See [what a task sees](../../reference/sandbox.md#what-a-task-sees) |
| `db_path` | Handed to the brain rather than to the model: `env` no longer carries `ISTOTA_DB_PATH` |
| `task_id` / `attempt` / `user_id` / `source_type` / `conversation_token` / `is_group_chat` | Which task attempt this is, passed as daemon-side facts rather than read back out of `env`, which the task can rewrite. Zero or empty for a direct brain call. NativeBrain uses them to name its session log |
| `is_fallback` | True on the fallback run of a rerouted attempt, set only by `executor._run_fallback`. The request-side twin of `task_usage.is_fallback` |
| `max_turns` | A per-request turn cap below the brain's own (an assignment wake's `per_wake_turns`). NativeBrain runs the lower of the two; the CLI brain ignores it |
| `egress_hosts` / `egress_log` / `egress_subject` | The task's reach for the daemon-side WebFetch: the hosts it may fetch (`None` = any public host), the `egress-refused.jsonl` path in the control directory, and the subject named in a refusal |
| `vpn` / `own_hosts` | Also for the daemon-side WebFetch: the sites it reads through the VPN, and Istota's own names, which it refuses |
| `tool_observer` | A `ToolObserver` told of every tool call and result, the calls of one step before their results. The task's outbound checkpoint, which works out from it who named a destination. What it raises is caught |
| `outbound_socket` | The checkpoint's socket for WebFetch on the native brain. On the CLI it is `WebFetchPolicy.outbound_socket` in the policy file |
| `outbound_hold_seconds` | How long WebFetch waits there for a verdict on an address, and that no answer refuses it. 0 where addresses are only counted. In the policy file on the CLI, as the socket is |
| `outbound_strict` | That an admin blocked some site for this task, so WebFetch makes no hop it got no answer about. By the same two routes |
| `images` | Prepared image attachments, in sender order. NativeBrain sends them as image content blocks; the CLI brain names the paths in a `Read` directive. No image bytes ride on the request |

## BrainResult

| Field | Notes |
|---|---|
| `success` | Final success/failure |
| `result_text` | Final response text (executor reconciles against trace via `_compose_full_result`) |
| `actions_taken` | JSON-encoded list of tool-use descriptions |
| `execution_trace` | JSON-encoded `[{"type":"tool"\|"text"\|"cm_boundary", ...}]` |
| `stop_reason` | `completed` / `cancelled` / `timeout` / `oom` / `terminated` / `transient_api_error` / `usage_limit` / `error` / `not_found`. `usage_limit` is a limit of the subscription, the quota or the billing: the brain is unavailable and a retry would not help. `terminated` is death by a signal other than SIGKILL. |
| `usage` | Per-attempt token and cost telemetry (`usage.telemetry.BrainUsage`), set on every return that can measure it, failures included |
| `brain_kind` | Which brain produced the result, for the usage row. Set by the brain, so it stays right on the fallback path |
| `model_used` / `effort_used` | The model and the clamped effort the brain actually ran with. Empty when unknown; the executor then records the requested values |
| `effort_requested` | The effort after the brain's default was filled and before it was clamped. The executor adds an `effort` trace entry when it differs from `effort_used` |
| `work_committed` | True when the run reached the model and may have run tools before failing (a success frame carrying a provider error banner). The in-brain retry loop does not re-run it; the failure goes to the fallback brain instead |
| `permanent_api_status` | The HTTP status of a provider failure that a repeat cannot change, such as a bad key, an unknown model or a prompt that is too long. Set by ClaudeCodeBrain from the status the CLI reports. The scheduler does not retry the task, and chooses the user's message by it. `None` for everything else, usage limits included |
| `partial_text` | What the model had written when a timeout or a `!stop` discarded the answer. A separate field so the scheduler's exact matches on `result_text` stay unchanged; `None` when nothing was written |

## ClaudeCodeBrain

Wraps the `claude` CLI subprocess. Owns:

1. **Command construction**: `claude -p --input-format stream-json --dangerously-skip-permissions --disallowedTools Agent Workflow --setting-sources user`, plus `--settings` (the `cli_settings_path` file, or the same document inline for a direct caller with tools), optional `--model`, `--effort`, `--advisor`, `--system-prompt-file`, `--append-system-prompt-file`, and (in streaming mode) `--output-format stream-json --verbose --include-partial-messages`, or `--output-format json --verbose` on the simple path. `--setting-sources user` keeps a `.claude/settings.json` or `CLAUDE.md` planted in the task's working directory from reaching later tasks. A text-only request is `claude -p -`, with `--tools ""` and `--strict-mcp-config`, and neither the skip-permissions nor the deny flags, so it has no built-ins and no MCP servers. A request with tools runs on the tool harness (below): the CLI also gets every built-in that acts on the machine denied, `--tools` naming only the granted built-ins that do not (WebSearch), `--mcp-config` naming the harness's MCP servers (the tool server, plus `istota_web` when WebFetch is granted), and `--strict-mcp-config`, so the account's claude.ai connectors and every other MCP server are absent. `Agent` + `Workflow` (the CLI's multi-agent fan-out) stay denied so Istota orchestrates through its own skills. Text-only invocations (empty `allowed_tools`, e.g. the sleep cycle) empty the tool set and emit no skip-permissions. The `--include-partial-messages` flag makes the CLI emit answer / reasoning text token-by-token as `stream_event` frames before the whole `assistant` block. Without it, the web and the REPL would get the answer all at once.
2. **Tool harness**: with tools granted, the CLI runs outside the sandbox and its tools run in the tool server under `req.tool_server_wrap`, the same process NativeBrain uses. The CLI starts the tool server itself as an MCP server, through a launcher that clears the CLI's environment and reports the server's pid to the daemon, which authorizes it with the proxies only when it descends from the CLI. When WebFetch is granted, a second MCP server, `istota_web` (`brain/_web_fetch_mcp.py`), serves the daemon-side WebFetch unwrapped in the daemon's network namespace, as native's runs, with no credential and no proxy access. The harness starts it as its own child. The CLI starts only `sandbox/stdio_relay.py`, which hands the CLI's pipes to the harness over a Unix socket and waits, so no MCP byte passes through it. Each harness has its own `CLAUDE_CONFIG_DIR` (a `settings.json` that only keeps the CLI's own cleanup out of the workspace, an onboarding seed and, under "subscription", a link to the daemon's credentials file), so nothing of the daemon's own `~/.claude` applies. The brain checks the CLI's `system/init` frame lists exactly the expected tools and servers, and each server holds calls until then. The CLI's credential is in the CLI's env only; nothing the model drives can read it on a sandboxed shape. A tool grant with no `harness` is refused. 
   Every run, with tools or without, is held to the model endpoint by `sandbox/cli_proxy.py`. `_held` is the one seam: it returns what to start, its env, and a `started(pid)` to call right after the spawn. bwrap gives the CLI a network namespace with a loopback and nothing else, and the daemon's files and processes as they are. Inside, `sandbox/cli_launcher.py` opens a listener on 127.0.0.1, hands it to the daemon over a Unix socket and execs the CLI, so the daemon's proxy answers in the namespace and dials from the daemon's network. The daemon takes a listener only from a descendant of the reported pid that is in another network namespace than its own. If that fails, the CLI does not start and the attempt ends with `stop_reason="error"`. `cli_proxy.namespace_wanted` says where there is a namespace: Linux, `[security] sandbox_enabled` and `[security.network] enabled`. Without one, the CLI has the proxy settings alone.

   **The stack's web container starts no CLI**, because it can make no namespace. So the two message classifiers (`executor.build_narrow_completer`'s CLI half) [ask the daemon](scheduler.md#answers-to-the-web-process) there, through `webui/cli_requests.py`. The biomarker explainer asks it on every install. `tests/test_web_cli_requests.py` names every function that builds a `BrainRequest` and why the web process starts no CLI through it.
3. **Subprocess**: `Popen` (streaming) or `subprocess.run` (simple), prompt via stdin to avoid `E2BIG` on large prompts, as a JSON message on the harness and as plain text otherwise; stderr drained on a background thread to prevent deadlock. Every harness run streams, as does every `task`-origin call and code review, so a timed-out review still records its usage; the daemon's other model calls (sleep cycle, shared briefing blocks, health OCR and explainer, conversation-context triage) take the simple path.
4. **Stream parsing**: line-by-line via `make_stream_parser()` from `_events.py`, dispatching `ResultEvent` → final result, `ToolUseEvent` / `TextEvent` → trace + on_progress, `ContextManagementEvent` → `cm_boundary` marker in trace. The `stream_event` partial frames parse into `TextDeltaEvent` / `ThinkingDeltaEvent` and go to `on_progress` only (never the trace); the trailing whole-block `TextEvent` / `ThinkingEvent` still records the trace and is deduped against the deltas executor-side (text via `_delta_seen`, thinking via `_thinking_seen`). On push surfaces (Talk) the deltas are dropped and `TextEvent` → `progress_text` stands.
5. **Cancellation**: polls `req.cancel_check()` between events; final re-check after the subprocess exits catches SIGTERM-style external kills.
6. **Timeout**: `threading.Timer` kills the process after `req.timeout_seconds`; result tagged `stop_reason="timeout"`.
7. **Signal deaths**: a negative returncode means the subprocess died on signal `-rc` (in a namespace the subprocess is bwrap, which reports a child killed by signal N as `128 + N`; `_cli_returncode` turns that back), checked after the cancellation and timeout branches so `!stop` still reports as a cancellation. `-9` keeps its OOM wording and `stop_reason="oom"` (SIGKILL is the OOM killer's and systemd-oomd's signature); every other signal returns "terminated by \<NAME\> (signal N)" with `stop_reason="terminated"`, a warning, and the trace attached. `is_signal_termination(text)` is the shared marker predicate the scheduler classifies on (the executor drops `stop_reason` at its return boundary, so the scheduler reads failure *text*).
8. **API retry**: wraps single-attempt execution in a 3-attempt loop when `is_transient_api_error()` matches (every 5xx, plus 408/425/429), waiting the provider's own `Retry-After` where one was supplied (capped at 60 s) and `API_RETRY_DELAY_SECONDS` otherwise. Retries do NOT count against the task's `attempt_count`. A quota/billing 429 is classified `usage_limit` *before* the transient check, so it reroutes to the fallback brain instead of being retried.
9. **Result fallback**: prefers `ResultEvent` → result file → stderr.

### Steering

On the harness, the CLI reads one JSON user message per line for as long as its stdin is open. `CliInput` (`brain/_cli_input.py`) writes the prompt first, then reads the feed every 2 seconds and writes each note as one more message. The CLI puts a note into its next model request, once the tool call that is running has ended. A caller without a feed, such as health OCR or the code reviewer, has its stdin closed after the prompt.

When the CLI prints a `result` that is an answer, the brain claims the notes that arrived in the meantime, writes them and closes stdin. After a `result` that is an error it claims nothing, so a waiting note is there for the retry or the fallback brain. The CLI exits once stdin is closed and it has no message left.

A note that the CLI gets while it is finishing its answer has a turn of its own: a second `system/init`, a second turn and a second `result` in the same process. The brain checks the CLI's tools again and puts a `notification` entry in the trace. For an interactive task `_compose_full_result` joins the two answers there. An automated task gets the last answer. Stdin is closed by then, so one task has one such round, and notes sent during it are dropped.

If the process fails after an answer, by an API error, a usage limit, a timeout or the death of its tool server, the brain returns the answer it already has. A retry or a reroute would run tools a second time. When a turn for a late note had begun, a line at the end of the answer says that the note could not be acted on. A cancelled task is still reported as cancelled, and a CLI whose tools do not pass the check still fails the attempt.

A text-only request reads no notes. `!steer` refuses a personal briefing on this brain for that reason (`executor.task_is_tool_less`).

### Envelope shapes on the simple path

`--output-format json` has two shapes, depending on the CLI version: an array of frames that ends in a `result` frame, or the bare `result` object. A dict whose `type` is `result` is wrapped as a one-element frame list, so one loop reads both. The test is on the value of `type`, because several callers ask the model for a JSON answer, and output that starts with `{` proves nothing.

Output from the CLI that has no terminal frame logs a warning. The single object has no init frame and so no `apiKeySource`, and its `cost_basis` is `unknown` (see [cost basis](../../reference/usage.md#what-a-cost-is)). The simple path passes `--verbose`, which makes the CLI print the array.

[Composing the result](executor.md#result-composition) is not in the brain: both brains return `(result_text, execution_trace)`, and the executor reconciles them.

## NativeBrain

`NativeBrain` runs the loop in `agent/` in the daemon's own process and calls a provider over HTTP. `llm/` has the provider clients, `session/` the compaction, the retries and the transcripts. Its tools run in the same tool server as the other brain's, over a socket pair it inherits. `NativeBrain.bound_to` ties a run to the task's provider and to the key for it.

It puts its system prompt together from three parts, in this order: a built-in block on using the tools, Istota's composed file, and the operator's file. That goes into `AgentContext.system_prompt`, which compaction never touches.

Two failures leave the context as it was. A compaction whose summary failed keeps the messages and tries again later. A provider that refuses replayed reasoning or a strict tool schema gets the request once more without it, and the feature stays off for the rest of the attempt. A provider error for a context that is too long is the exception: if the summary fails there too, the attempt fails.

Three options are off, or at the lower value, because of what the evals showed:

- `compaction_background` is `false`: the main model of the evals got slower with it.
- `tool_failure_nudge_after` is `0`: the hint did not reduce failed tool calls.
- `prompt_cache_ttl` is `"5m"`: both providers in the evals cache by themselves and ignore the field.

What an operator can set, and how a task runs, is in [How a task runs on the native brain](../../reference/configuration/models-and-brain.md#how-a-task-runs-on-the-native-brain). To run the loop from a checkout, see [Run the native brain locally](../run-the-native-brain-locally.md).

## Brain fallback (availability failover)

When the primary brain is **unavailable**, the executor reruns the same attempt through a configured fallback brain. There is no new row, and no attempt is charged. Three parts work together:

- **Classification.** Each brain maps "I am unavailable" onto a `stop_reason`. `usage_limit` (a shared `is_usage_limit_error` detector, so it works on CLI output and native error bodies) covers subscription/quota/billing exhaustion; `not_found` a missing binary; `transient_api_error` a provider capacity signal (429 / 5xx / 529 / network-level) that survived the primary's own in-brain retries.
- **Portable aliases.** `CANONICAL_ROLES = ("fast", "general", "smart", "classifier")` in `brain/_aliases.py` is the one list of tiers, which both brains read. A requested model that is a canonical tier — or a custom alias the operator flagged `portable = true` — re-resolves in the fallback's namespace (model *and* effort). Any other pin is an id of the provider the task ran on, and crosses when the fallback brain reaches that provider (`executor._target_reaches`). So a `claude_code` pin survives a fallback to `native` only when `[brain.native] provider` or `providers` names `anthropic`. Otherwise the fallback's own default is used and the reply carries a one-line italic note naming the dropped pin.
- **Availability breaker.** A process-global, thread-safe breaker keyed by primary kind. The **trigger set** (reroute this attempt) is `{usage_limit, not_found}`, plus `transient_api_error` when `fallback_on_transient` (**on by default**). The **cooldown set** (skip the primary entirely on later tasks for `fallback_cooldown_seconds`) is `{usage_limit, not_found}` only — `transient_api_error` is excluded because it is transient by definition. `oom` / `timeout` / `cancelled` / `error` never trigger fallback; they are task outcomes. The cooldown is a **deadline**, and `fallback_cooldown_seconds` is its ceiling: on a `usage_limit` from a subscription brain the window ends at the quota's own reset, read from `usage/subscription.py`'s disk cache, floored at 60 seconds and capped at the configured cooldown. So a limit hit shortly before a reset does not keep every task on the fallback for the whole cooldown.

Config: `[brain] fallback` (`""` = none), `fallback_on_transient`, `fallback_cooldown_seconds`. An unknown kind is neutralized at config load with one warning, as is a self-fallback. With a `source_type_overrides` entry that routes elsewhere, a value equal to `kind` stays, since it is a real target for those tasks. `effective_fallback_kind` carries the per-task half: it returns None where the fallback equals the resolved config's own kind, or names a kind the deployment has not configured. A task whose room or job pins a brain kind gets no fallback at all: `resolve_brain_kind` clears `fallback` when it admits the pin, so the task fails with the pinned brain's own reason. The breaker, the availability record and the operator alert fire on a persistent unavailability whether or not a fallback is configured; only the reroute itself needs one. There is one fallback level. If the fallback is also unavailable for the *same* class of reason, its failure text is tagged `executor.FALLBACK_EXHAUSTED_MARKER` and `scheduler._format_error_for_user` turns it into "both my primary and backup brains are unavailable" rather than echoing a raw provider error. Otherwise the task fails or retries normally.

### Degraded-brain policy for automatic work

The sleep cycle and shared-block synthesis call the primary brain *directly* rather than through the executor's fallback wrapper, so they skip when the brain is unavailable. Two config-free helpers give them the executor's signal: `primary_brain_unavailable(brain_config)` (consult before a call or batch) and `report_brain_result(result, brain_config)` (feed the outcome back; returns a reason only on the closed→open transition, so exactly one operator alert fires). Whichever caller hits the limit first opens the breaker and alerts, and the rest skip in silence until the cooldown ends.

`brain/_postures.py` declares one of three postures for each automatic task that calls a brain: **skip** (it can wait: the sleep cycles, the review of task traffic, shared-block synthesis, location discovery), **pin** (it should not run on the fallback: briefings, scheduled prompts with a model of their own) or **fail_clean** (a visible failure is better than an empty result: health OCR, the biomarker explainer, command jobs). It is a declaration to read, not a mechanism: each task carries out its own posture. A task not listed just routes through the executor's fallback wrapper. The admin dashboard reads the same breaker (`brain_status`) to show whether the primary is degraded and which brain is actually serving.

## API error helpers

| Function | Purpose |
|---|---|
| `parse_api_error(text)` | status_code / message / request_id from `API Error: NNN {json}` **or** the bodyless `API Error: NNN <text>` the CLI also emits |
| `is_transient_api_error(text)` | True for a capacity status (`408`, `425`, `429` or any `5xx`) or a network-level failure (connection reset / timeout / DNS). The network branch is gated on the `API Error` marker (or an unambiguous errno) so prose can't trip it, and an explicit status wins over the body text |
| `is_permanent_api_error(text)` | True for a request-shaped failure — `400/401/403/404/405/413/414/422`, context-length, content-filter. No retry, no fallback attempt |
| `api_error_stop_reason(text)` | The single classifier: `usage_limit` > `error` (permanent) > `transient_api_error` > `None` when the text is not a provider error at all |
| `is_api_error_banner(text)` | True iff the text *is* a bare API-error banner. `claude -p` can report a provider failure as a **success** result frame with the error as the whole answer; without this it would reach the user as the answer, and never the fallback |
| `parse_retry_after(text)` | The provider's requested wait, capped at `RETRY_AFTER_MAX_SECONDS` (60s). Honoured by both brains' retry loops in place of the fixed/exponential delay |

They are in `brain/claude_code.py`. Pick the right one: `parse_api_error` answers whether a text contains a status code, which is enough to format a known failure. A caller that would throw away a finished answer uses `is_api_error_banner`. The transient statuses are every 5xx plus 408, 425 and 429 (`_status_is_transient`), because proxies in front of a provider send codes of their own.

`claude_code` tries 3 times, and `native` retries up to 3 times, before the failure counts as the task's. The wait is the provider's `Retry-After`, capped at 60 seconds. Without one it is 5 seconds on `claude_code` and an exponential backoff, at most 120 seconds, on `native`. The native brain has its own equivalents over arbitrary OpenAI-compatible bodies (`_classify_native_error`, `session.retry.classify_error`); `session.retry.extract_status_code` recovers the status the provider layer stamps in as `HTTP NNN:` so native's message-only call site classifies as precisely as a status-carrying one.

## Configuration

The settings are in [Models and brain](../../reference/configuration/models-and-brain.md). `source_type_overrides` maps a task's `source_type` to a brain kind. An unknown kind there is logged and ignored.

### Per-room and per-job brain

A room or a CRON.md job can pin its own brain kind. The pin is stored on `rooms.brain` or `scheduled_jobs.brain` and copied to `tasks.brain` when the task is created, so a change made mid-flight does not affect a task already running; retries and subtasks inherit it. The full order is `tasks.brain` > `[brain.source_type_overrides][source_type]` > `[brain] kind`, resolved by `resolve_brain_kind(source_type, brain_config, override=task.brain)`.

A pin is admitted only when it names a kind `make_brain` can build, that kind is configured, and the operator listed it in `[brain] room_selectable`, which is empty by default. Anything else is logged once as a WARNING and resolution falls through to the source-type layer; the task is never failed for it. Only an admin may set a pin: from chat with `!brain`, from the web room settings, or with `brain` on a CRON.md job, which `cron_loader` drops at sync for a non-admin. An admitted pin also clears `fallback`, as described under the fallback section above.

## Adding a new brain

1. Create `brain/<name>.py` with a class implementing `Brain.execute()`.
2. Add the kind string to `config.BRAIN_KINDS` (which `KNOWN_BRAIN_KINDS` is built from), to `make_brain()` in `brain/__init__.py`, and to `BRAIN_KIND_LABELS` and `BRAIN_CONFIG_BLOCK` there.
3. Extend `BrainConfig` (or add a nested config dataclass) for new knobs.
4. Run the brain's tools through the tool server with `req.tool_server_wrap`. The model call itself runs in the daemon or in a process outside the sandbox, so a new endpoint does not go on the sandbox's CONNECT allowlist (`_build_network_allowlist()`), which names no model host.
5. Tests: instantiate the brain, mock its transport (HTTP / subprocess), verify it produces correct `BrainResult` shapes for the standard cases (success, transient retry, cancel, timeout, oom, malformed output).

The executor needs no change, since the configuration selects the brain.
