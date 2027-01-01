# Executor

The executor (`executor.py`) turns a claimed task into a model run. It assembles the prompt, builds the environment, sets up the sandbox and the proxies, and calls a brain. The [brain](brain.md) owns the call to the model, the parsing of its stream and the retries of the provider's errors. What happens before and after is in [Tasks](tasks.md).

## Prompt assembly

`build_prompt()` returns a `ComposedPrompt`, a frozen dataclass with two strings, `system` and `user`. The split is by authority. The question for each layer is whether it has to stay word for word for the life of the task. Standing instructions go to `system` and reach the model outside the message history; task material goes to `user`, which is the model's first turn and the only half a native compaction may summarize.

**System half**, the standing instructions:

1. **Header**: role definition, user_id, current datetime, task_id, conversation_token, the room identity line and, in a room, the room card, source, output target, the per-user email address, a line that says the database is reachable only through skill CLIs (its path is left out on purpose), and the task's privileges
2. **Emissaries**: constitutional principles from `config/emissaries.md` (skipped for briefings)
3. **Worldview**: the positions the agent judges from, `config/worldview.md`, under `worldview_enabled` (skipped for briefings)
4. **Persona**: the operator's `PERSONA.md` at the file root, the same for every user and every room; while that file is unreadable, the last good copy recorded by the sync, then the shipped `config/persona.md`. An empty operator file means the shipped persona (skipped for briefings)
5. **Workspace layout** (`## User's accessible resources`): one line about the workspace, the folders of the user's groups, the calendars that CalDAV discovery found, the calendars shared with Istota as a feed and Istota's own, and the folders shared over Open Cloud Mesh. What another server shares is listed by id, host and access only, because its name is somebody else's text
6. **Tools**: available tools documentation (file access, browser, CalDAV, email)
7. **Rules**: resource restrictions, confirmation flow, subtask creation, output format
8. **Guidelines**: channel-specific formatting from `config/guidelines/{source_type}.md`
9. **Skills changelog**: "what's new" if skills updated since last interaction
10. **Skills documentation**: concatenated skill `.md` files, selectively loaded

An assignment wake adds a `## Assignment` section after the persona (its guidelines and charter) in place of the response-format section, and the wake's own sections replace the request in the user half.

**User half**, the task material:

1. **User memory**: `USER.md` content (skipped for briefings)
2. **Pinned files**: the user's workspace pins, listed by reference
3. **Knowledge graph facts**: the user's lasting facts, the ones that match the request, and recently ended ones that the request or a recalled passage mentions, from `known_facts_block()`, under `max_knowledge_facts` (skipped for briefings)
4. **Group memory**: `GROUP.md` for each of the task's groups
5. **Channel memory**: `CHANNEL.md` content (when `conversation_token` is set); fenced as other people's text in a shared room
6. **My notes**: in a shared room, the principal's private notes about it (`config/rooms/<token>.md` in their own workspace)
7. **Dated memories**: last N days of extracted memories (via `auto_load_dated_days`)
8. **Recalled memories**: BM25 search results (when `auto_recall` is enabled)
9. **Learned playbooks**: `_recall_playbooks()` BM25/vector hits over `source_type="playbook"` (when `playbooks.enabled`; skipped for automated / `skip_memory` tasks, except an assignment wake)
10. **Conversation context**: previous messages (selected by the context module)
11. **Linked room**: for a private-room turn that replies about a shared room, that room's recent transcript, fenced
12. **Confirmation context**: previous bot output for confirmed actions, and the web addresses that the approval opened
13. **Relay context**: for a Talk, web, SMS or WhatsApp task that is a relay's recipient task, the question another user relayed to this one
14. **Assignment notices**: for a turn in an assignment's home room, the assignments whose notice there still waits for the user, by id and title
15. **Mail notes**: for a keeper of an account nobody signs in to, the notes that the message may answer, each with the mail's sender and subject, fenced
16. **Request**: a `Replying to` quote when the turn replies to a message, then the actual prompt text + file attachments. For a scheduled job with a `precheck`, the command's output follows, fenced

"Skipped for briefings" means the briefing skill sets `exclude_memory` / `exclude_persona`. A shared room also leaves the sender's ambient memory out (`USER.md`, pins, recall, knowledge facts, playbooks), and a withheld `memory` scope drops recall.

A brain that compacts its message history may summarize the user half and never the system half. No line in the system half may therefore point at material in the user half, because the material can be gone while the instruction stays. That is why the workspace layout and the time lines are in the system half, although they read like task facts: rules in that half name them. `tests/test_prompt_golden.py` holds the shape of both halves.

A dry run prints both halves under fixed `===== SYSTEM =====` and `===== USER =====` labels and returns before writing either half; it calls no model to pick the older messages, and attachment copies go in the control directory of task 0. A real run writes the user half to `prompt.txt` and the system half to `system_prompt.txt`, both in the task's control directory, `{temp_dir}/.control/{user_id}/task_{id}/`. The executor makes it with mode `0700`, and no task can write to it.

## Brain invocation

Once the prompt and env are built, the executor composes a `BrainRequest` and calls `make_brain(...).execute(req)` on the brain that [`resolve_brain_kind`](brain.md#per-room-and-per-job-brain) picks. For a native task the executor also binds the brain to the task's provider (`tasks.provider`) and lays the user's own key for that provider over the deployment's. The request has the user half as its prompt, the path of the system half, the granted tools, the environment, the timeout, the model and effort, and the callbacks. [BrainRequest](brain.md#brainrequest) lists every field. `tool_server_wrap` is the one that keeps the brain out of the sandbox's business: it wraps the tool server's command in bubblewrap when the sandbox is on. A `claude_code` request with tools also carries `harness`, the `HarnessSpec` the CLI runs its tools through: the CLI's own env (`build_harness_cli_env`, the only env that holds its credential), the harness root under `{temp_dir}/.harness/{user_id}/task_{id}`, and the WebFetch policy. The executor sets it whenever `claude_code` is the routed kind or the fallback the task may reroute to.

The two system paths are separate channels with different owners. `composed_system_prompt_path` is Istota's own, generated per task, and required: a brain that skipped a missing file would run the task with the user half alone. `custom_system_prompt_path` is the operator's, and optional: a configured file that no longer exists is left out. Each backend keeps its own override position: `NativeBrain` composes built-in coding block, then Istota's file, then the operator's, into `AgentContext.system_prompt`, which compaction never touches; `ClaudeCodeBrain` passes the operator file with `--system-prompt-file` (which replaces the CLI's default harness prompt) and Istota's file with `--append-system-prompt-file` (which does not). A direct caller without tools, such as the sleep cycle, shared-block synthesis, health OCR or the code reviewer, passes no composed path.

The control directory is guarded twice. `build_bwrap_cmd` binds it read-only after every other bind, which covers everything in the sandbox. `native_fs_roots` also returns it in both `read_only` and `write_denied`, for the file tools of the tool server. That second guard is the only one where no sandbox is active, and without it a task could rewrite the instructions it runs under. The read root is there because the directory holds the task's prepared images and is inside no write root. Only the task's own directory is bound.

The brain returns a [`BrainResult`](brain.md#brainresult). The executor composes the final text from it (below), and the scheduler validates it. How each brain starts its process is in [Brain](brain.md#claudecodebrain).

## Environment variables

The executor builds a minimal, clean environment for the subprocess. `build_clean_env()` starts with PATH, HOME, USER, LOGNAME, PYTHONUNBUFFERED, and configured passthrough vars (`LANG`, `LC_ALL`, `LC_CTYPE`, `TZ`), plus `ISTOTA_CLI_AUTH` (the `claude` CLI's auth mode, a name rather than a secret), and `ISTOTA_ADMINS_FILE` / `ISTOTA_CONFIG_PATH` where those are set. The last one makes a subprocess read the config that the daemon loaded.

`BASH_ENV`, `SHELLOPTS` and `BASHOPTS` are filtered out of what it inherits. It then sets `SHELLOPTS=pipefail` last, from `sandbox.shell_exec.pipefail_env()`, so that any bash below a task reports a failure in the middle of a pipeline. It is `SHELLOPTS` and not `BASH_ENV` because it names options and cannot name a file to source.

The task's env is built on top of that by `sandbox.task_env.build_task_runtime`, which also sets up the per-task proxies. The main env vars it injects directly are the core identity ones (`ISTOTA_TASK_ID`, `ISTOTA_USER_ID`, `ISTOTA_CONVERSATION_TOKEN`, `ISTOTA_DEFERRED_DIR`, `ISTOTA_SKILL_PROXY_SOCK`, `ISTOTA_BOT_DIR_NAME`, `ISTOTA_EXPERIMENTAL_FEATURES`, `ISTOTA_USER_TZ`, plus `ISTOTA_SANDBOXED` when bwrap is in effect), a few path/runtime vars (`ISTOTA_WORKSPACE_PATH`, its compatibility alias `NEXTCLOUD_MOUNT_PATH`, `BROWSER_API_URL`, `BROWSER_VNC_URL`), the package-cache placement (`UV_CACHE_DIR`, `npm_config_cache`, `XDG_CACHE_HOME`, and `HF_HOME` pointed back at `$HOME/.cache/huggingface`, where the downloaded model is bound) when the sandbox is on and a cache root resolves, and, with a devbox, the `ISTOTA_DEVBOX_*` set.

Database paths (`ISTOTA_DB_PATH`, `HEALTH_DB_PATH`, `LOCATION_DB_PATH`) go into the skill proxy's environment instead and never reach the subprocess. `ISTOTA_TASK_ATTEMPT` goes there too. `tasks transcript` uses it to withhold the transcript that the calling run is still writing, so the model must not be able to change it.

Everything else comes from the skill manifests: the Nextcloud, CalDAV, IMAP and SMTP credentials, service tokens and per-user secrets. Each skill's `skill.md` frontmatter declares its env vars in the `env:` block; `build_skill_env()` walks the loaded skill index and resolves each `EnvSpec` against the task's `EnvContext`.

`EnvSpec` sources: `config` (dotted config path with `when` guard), `template_file` (auto-create from template), `secret` (per-user encrypted secret), `user_id` (the task's user id, for skills that scope by it), `setup_env` (skill-defined hook in `__init__.py:setup_env(ctx)` — used by `developer` for `DEVELOPER_REPOS_DIR`, which it derives per task as `{repos_dir}/{user_id}` and is the sole producer of, for the git credential helper, for the `gh` / `glab` / `tea` wrappers it writes into the attempt's own directory in `.developer`, and for the `exec-shims` in it that route builds into the devbox; and by `google_workspace` for its OAuth token).

A spec with `gate_has_discovered_calendars: true` resolves only when CalDAV discovery found a calendar. Discovery is best effort: `discover_calendars_for_task(task, config)` returns `[]` when CalDAV is unconfigured / unreachable / the user owns no calendars. The same helper is reused by the scheduler's two subprocess paths (`_execute_skill_task`, `_execute_command_task`), so the gate works the same for all three kinds of task. A skill task runs it only when the skill it names declares a gated spec (`skills._env.needs_discovered_calendars`), so a feeds or money run sends no CalDAV requests.

See [environment variables reference](../../reference/environment-variables.md) for the full list, and [credentials](../../reference/credentials.md) for the instance's credentials and a user's own.

## Credential proxy and authorization

When the skill proxy is enabled (default), credential variables are split out of the model's environment via `_split_credential_env(env, credential_set)` and routed through a Unix socket proxy. `derive_credential_set(skill_index)` returns every variable declared with `sensitive: true` across all skills.

Authorization is decoupled from skill selection. `derive_authorized_skills(selected, skill_index, ctx)` returns the union of selected skills plus any skill whose sensitive `EnvSpec`s actually resolve under the task's context. So a user with Karakeep configured can always reach `KARAKEEP_API_KEY`, even when skill selection did not pick the bookmarks skill for a given prompt. This resolution passes `fallbacks_disabled=True`. Otherwise a value set for the whole instance would authorize the skill for every user.

`derive_skill_credential_map(authorized, skill_index)` builds the per-skill map the proxy uses, so a skill CLI sees only the credentials that its own manifest declared. `derive_lookup_allowlist(authorized, skill_index)` is what the proxy answers to `istota-credential env <VAR>`. `_PROXY_LOOKUP_BLOCKED` is subtracted from it, whatever a manifest says: `ISTOTA_SECRET_KEY`, the master key, plus the outbound proxy variables (a proxy URL can carry basic-auth userinfo) and the daemon credentials injected into single skills. A sensitive value resolved from config is the instance's, such as the bot's Nextcloud and mailbox passwords, and is left out of the union unless its spec sets `by_name`; only the developer forge tokens do, for the git credential helper.

See [the task sandbox](../../reference/sandbox.md#credentials) for what is refused and logged.

## Streaming events

The brain emits `StreamEvent`s (defined in `src/istota/brain/_events.py`) which `executor_stream.TaskStreamAdapter.on_event` maps to typed `TaskEvent`s and writes to the `task_events` log via `EventWriter.emit()` (`src/istota/events.py`). The table is the one channel for progress. In-process consumers (`TalkEventSubscriber`, `LogChannelSubscriber`, `PushNotificationSubscriber`) and the web SSE endpoint read from it.

The `TaskStreamAdapter.on_event` mapping:

- **ToolUseEvent** -> `tool_start` (gated by `progress_show_tool_use`); NativeBrain also emits `ToolEndEvent` -> `tool_end` and `ToolProgressEvent` -> `tool_progress`
- **TextEvent** -> `progress_text` (gated by `progress_show_text`); per-token `TextDeltaEvent` -> coalesced `text_delta` on stream surfaces only
- **ThinkingEvent / ThinkingDeltaEvent** -> coalesced `thinking` (stream surfaces only)
- **SteerEvent** -> `steer`, one per `!steer` note the model got
- **TaskNotificationEvent**: a new turn began after one that had answered. It has no event kind of its own; on stream surfaces the text held so far goes out as a finished answer
- **ResultEvent**: the final result, in `BrainResult.result_text`
- **ContextManagementEvent** -> `context_management`, and a `cm_boundary` marker in the trace

The full `TaskEvent` kind set: `task_started`, `tool_start`, `tool_end`, `tool_progress`, `progress_text`, `text_delta`, `thinking`, `steer`, `context_management`, `brain_fallback`, `confirmation`, `confirmed`, `result`, `error`, `cancelled`, `done`. `brain_fallback` marks a run that continues on the fallback brain; `confirmed` is never emitted live, it is a `confirmation` relabelled in place once approved. The scheduler emits the terminal frames (`confirmation` / `result` / `cancelled` / `error` + `done`) and calls `writer.finish()`.

Cancellation is polled between events via the `cancel_check` callback, which calls `db.is_task_cancelled()`. The brain kills its subprocess and returns `stop_reason="cancelled"` when the check returns True.

## Result composition

The result goes through `_compose_full_result()` (defined with its helpers in `session/result.py`), which has two mechanisms that share a `_last_substantial_region()` walker. Both replace `result_text` within one turn of the model; neither glues recovered text to that turn's final output.

**When the run had more than one turn.** A `notification` entry in the trace marks a turn that began after an answer: a background task reported, or a `!steer` note arrived with the answer. For an interactive task each turn is composed on its own. The earlier answers are then joined to the last one with a blank line, without the parts that the last one repeats. An automated task gets the last answer.

**After a compaction.** When any `cm_boundary` events exist in the trace, segments the trace at those boundaries and returns the last region whose text is at least 200 chars (`_CM_SEGMENT_MIN_CHARS`). Always runs when CM events are present, including for automated tasks (scheduled / briefing / heartbeat). A `result_text` that already holds the whole region stands, unless it also repeats text from outside the region. Falls back to `result_text` if no segment qualifies.

**When the answer is too short.** Otherwise it segments the trace by both `tool` and `cm_boundary` events and returns the last region of at least 500 chars (`_TRAILING_REGION_MIN_CHARS`). Gated by **both** `_is_automated_task(task)` returning False **and** `_is_terse(result_text)` returning True (text shorter than 150 chars or matching a short reference regex like "see above" / "done" / "ok"). Tasks with structured output and answers of ordinary length are left alone.

**Only the final message counts.** The channel guidelines tell the model that text between tool calls is shown as progress and is not the saved reply. Both mechanisms therefore look only at the region after the last `tool` entry (`trailing_only`). The exception is an answer that points back ("see above", "done"), where the model itself says that the answer is earlier.

**`_ensure_final_answer`** is the tail of both paths. When `result_text` is empty and nothing was recovered, it adopts any text after the last tool call however short, and otherwise returns "The turn ended without a final response." with the last earlier region appended under a label, so that nobody takes the earlier text for the answer. Automated tasks are exempt because their output is parsed rather than read. Callers that interpret a result use `is_no_final_answer()` to tell composer-synthesized text apart from something the model wrote; the scheduler's confirmation gate and memory indexing both do.

Every override emits a single `compose_full_result: mechanism=… task_id=… original_chars=… recovered_chars=…` line at INFO.

Result priority: ResultEvent > result file > stderr > fallback error.

## Output validation

`detect_malformed_result()` (in `session/result.py`, called by the scheduler on a successful result) checks for leaked tool-call XML in the output:

- **Strict mode** (whenever Talk is one of the resolved delivery destinations): any `</parameter>`, `</invoke>`, `<thinking>` outside code fences is flagged
- **Lenient mode** (other targets): only flags when the entire output is syntax fragments (< 20 chars of real content)

A malformed result counts as a failure and is retried.

## Security functions

| Function | Purpose |
|---|---|
| `build_clean_env()` | Minimal env every task and model subprocess starts from. Never carries the `claude` CLI's credential |
| `build_model_cli_env()` | `build_clean_env()` plus the outbound proxy and CA-bundle variables and the CLI's credential for `[brain.claude_code] auth`, from config (`llm.providers.cli_credential_env`). Used by every daemon-side model call with no task behind it: conversation-context triage, the self-check execution test, and the direct `BrainRequest` builders (OCR, the explainer, the sleep cycle, shared blocks, the code reviewer). |
| `build_harness_cli_env()` | `build_model_cli_env()` with the user's own `anthropic` key laid over it under "api_key", plus the harness's CLI switches and `MCP_TOOL_TIMEOUT`. The whole env of a CLI on the tool harness; the task's `ISTOTA_*` names go to the tool server instead |
| `build_allowed_tools()` | Returns `["Read", "Write", "Edit", "Grep", "Glob", "Bash", "BashOutput", "KillShell", "WebSearch", "WebFetch"]`. Both brains offer only the granted tools (NativeBrain's filter, and the set the CLI's tool harness offers), and the list is the non-empty/empty signal for tool-bearing vs text-only tasks. `WebSearch` runs server-side (titles + URLs only), so page reads are steered to the `browse` skill. Nothing here is scoped by identity unless `[brain.native.web_fetch] admin_only` is set, in which case `WebFetch` is dropped for a non-admin. A guest's turn, and a correspondent's turn the user has not allowed `web`, get the eight core tools only, with no `WebSearch` or `WebFetch`. |
| `_split_credential_env()` | Separates vars out of the model's env for proxy routing. Called twice — once with the credential set, once with the proxy-only set |
| `derive_credential_set()` | Sensitive variable names across all skill manifests |
| `derive_proxy_only_set()` | The second bucket: `ISTOTA_DB_PATH` and `ISTOTA_TASK_ATTEMPT` plus manifest `proxy_only: true` vars (`HEALTH_DB_PATH`, `LOCATION_DB_PATH`). Routed to the proxy: no secrets, but values the model has no use for |
| `derive_authorized_skills()` | Selected skills ∪ skills whose sensitive `EnvSpec`s resolve under this task's context. Takes `hook_env` so a credential produced by a `setup_env` hook (the `google_workspace` case) can authorize its own skill |
| `derive_skill_credential_map()` | Per-skill credential map used by the proxy |
| `derive_lookup_allowlist()` | Vars the proxy will respond to over `istota-credential env`, minus `_PROXY_LOOKUP_BLOCKED`. A sensitive value resolved from config is left out unless its spec sets `by_name` |
| `discover_calendars_for_task()` | Best-effort CalDAV discovery; returns `[]` on any failure. Reused across LLM and subprocess dispatch paths |
| `build_bwrap_cmd()` | Wraps a command in bubblewrap. The mounts themselves are data, in `sandbox/plan.py` |
| `custom_system_prompt_path()` | `config/system-prompt.md` as an absolute path when `[brain] custom_system_prompt` is on. Bound into no sandbox: both brains read it in the daemon or the unsandboxed CLI |
| `_build_network_allowlist()` | The `host:port` allowlist of the CONNECT proxy |
