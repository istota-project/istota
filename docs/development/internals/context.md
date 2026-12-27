# Conversation context

`context.py` decides which earlier messages go into the prompt. The executor fetches the history and applies the recency window (step 2 below, `_apply_recency_window_talk` and `_apply_recency_window_db`) before `context.py` sees it. The settings and their defaults are under [`[conversation]`](../../reference/configuration/messaging.md#conversation).

## Selection algorithm

1. Fetch the conversation's recent messages: the last `lookback_count` (25) from the DB, or up to `talk_context_limit` (100) from the Talk cache for a Talk task
2. Apply recency window: if `context_recency_hours` > 0, exclude messages more than that many hours older than the newest message, while always keeping at least `context_min_messages` (10)
3. If `use_selection` is off, or total <= `skip_selection_threshold` (3): include all, skip LLM selection
4. Most recent `always_include_recent` (5) messages are always included
5. Older messages are triaged by a fast model that returns which message IDs are relevant to the current request. Triage runs on the task's own brain (`executor._build_triage_completer`): a `claude_code` task triages with `selection_model` via the CLI subprocess, a `native` task through a one-shot completer on its own provider
6. Selected older messages + guaranteed recent messages are combined in chronological order
7. On any triage error, including a brain that cannot be built, every older message is kept. That costs tokens, but losing history without a word would be worse

Reply-to messages are force-included whatever the selection says. The descriptions of the tools that ran are added after each of the bot's answers, so that the model sees what it did.

## Talk context

Talk tasks read a local cache, the `talk_messages` table that the Talk poller fills (`_build_talk_api_context` in `executor.py`). Bot responses are captured in the cache via `:result` reference IDs. If the cache read fails or returns nothing, the task falls back to the DB context below.

Cache size is bounded per conversation (`talk_cache_max_per_conversation` in `[scheduler]`, default 200). The Talk context limit (`talk_context_limit`, default 100) controls how many messages are read from that cache.

## DB context

Every other task (web, email, SMS, WhatsApp, CLI and the rest) uses DB-based context from earlier tasks matching the conversation token (`_build_db_context` in `executor.py`).

A `!steer` note belongs to the turn it was sent to and is never a turn of its own, so it does not count against the limits above. `messages.steered_task_id` names that turn, and `db.with_steer_notes` attaches the note to it for every reader of earlier tasks. The formatter writes it between the question and the answer:

```
[15:48] alice: tell me about the sea
[15:49] alice (note while you worked): also add a joke about a horse
[15:48] Bot: ...
```

A note that the run never got says so. That is one dropped at the end of the task, or one read only by an attempt that failed, since the next attempt starts without it. A note taken in the last moment of a run, which the CLI never got, does not say so.

## Shared rooms

In a room more than one person reads, three things change. The full model is in [rooms and multi-user chat](rooms.md).

- **Unanswered turns are history too.** Every turn is recorded whether or not the speech gate answered it, so the history holds turns nobody addressed to the bot. An unanswered turn has no bot response after it.
- **Other people's turns are fenced.** Both history formatters take the task's user as the principal and wrap every other participant's turn as `ROOM PARTICIPANT MESSAGE`, including a guest or an outside correspondent stored with a label and no user id. The bot's own earlier answers are not fenced. In a room several people have written in, the `Replying to` quote is fenced as `QUOTED MESSAGE`.
- **History does not stop at a join.** The bot uses a room's whole history whoever joined since. A turn from when one person alone read the room is cut to what the transcript shows (`db.turns_as_the_room_shows`): no actions, no job prompt, no result that was not posted. In a room others read, a job or a briefing is cut that way whenever it ran.

## Background task exclusion

Scheduled, briefing, subtask and heartbeat tasks are excluded from the DB conversation history. Otherwise the output of jobs would crowd out the conversation. `previous_tasks_count` then adds back the last few tasks in the same conversation, jobs and briefings included, so that a reply to one of them makes sense. Subtask and heartbeat tasks stay excluded there too, since a subtask's prompt is not something the user said.
