# Assignments

An assignment is a goal that Istota carries over days. This page covers `src/istota/assignments/`: the tables, how a wake is created, run and finished, and who may change the state. What a user sees is in [Assignments](../../reference/assignments.md).

It is a package of the core and not a module, because a wake needs a source type, a queue and columns on `tasks` and `task_usage`, all in the framework database.

| Module | What it holds |
|---|---|
| `store.py` | Row access for every assignment table, on the caller's connection. It commits nothing and decides nothing |
| `lifecycle.py` | One function per change of state, and the user's other writes |
| `caller.py` | Who is asking: the user's own turn, a wake, or neither |
| `wakes.py` | Creating a wake, pickup, finishing, and cleaning up wakes whose task is gone |
| `budget.py` | What was spent, and whether another wake may start |
| `charter.py` | Checking and rendering the charter, the assignment's folder, `CHARTER.md` |
| `scratchpad.py` | Reading and repairing `SCRATCHPAD.md`, and its snapshots |
| `validators.py` | The checks of mechanical items. They read files a wake wrote, under a size limit and with no link followed |
| `prompt.py` | The wake's prompt |
| `view.py` | The board that the CLI and the settings page share |

The CLI is `skills/assignment/`, the page's routes are `webui/assignment_routes.py`, and the bell notices are in `notifications/resolvers/assignment.py`.

## The tables

`assignments` has one row per goal, and eight tables hang off it: items, frozen commitments, wakes, snapshots, inbox, actions, attempts and events. [Database](database.md#assignments) lists them. Their timestamps are ISO-Z, while `tasks` uses SQLite's `datetime('now')`. A space sorts below a `T`, so convert before you compare the two.

`tasks.assignment_id` says which assignment a wake belongs to. `task_usage.assignment_id` is copied from it, and outlives the task. The budget is the sum of `cost_usd` over that column, which the model cannot write.

## One writer of the state

`store.set_state` writes `state`, `state_reason` and `waiting_on` together, and only `lifecycle.py` calls it. `store.update_assignment` refuses `state`. Each function in `lifecycle.py` opens a write transaction, reads the current state again, checks that the change is allowed, and adds a row to `assignment_events`. The states are `draft`, `sleeping`, `active`, `waiting`, `paused`, `completed` and `abandoned`.

After a wake, a change applies only while the assignment is still `active` and no later wake exists. A pause that the user set during the wake therefore stands.

## Creating a wake

The scheduler's `assignments` gate runs `reap_orphans` and then `dispatch_due`, which is the only code that creates a wake. A user's "wake now" only makes the assignment due. For each due assignment, one transaction reads the row again, checks the budget, creates the task and the `assignment_wakes` row and sets the state to `active`. Two ticks cannot wake one assignment twice.

The task has `source_type` and `queue` set to `assignment`, `max_attempts = 1`, no conversation and no destination. The next wake is the retry.

The queue is a lane of its own: the third phase of [`WorkerPool.dispatch`](scheduler.md#worker-pool), with `[assignments] max_workers` (2) and `user_max_workers` (1) as its caps. A wake takes no slot from a chat or a job.

## Running a wake

`execute_task` calls `start_wake`. If the assignment is no longer active, the wake ends there and no model runs. Otherwise pickup reads the scratchpad, takes the `before` snapshot, claims the waiting inbox events and builds the prompt. The charter is in the system half, in place of the response format, and the wake's status, items, hand-offs and inbox are in the user half.

A change to the scratchpad between two wakes becomes an untrusted inbox event. Any of the user's tasks can write that folder, so the code cannot say who made the change. An `assignment note` from the user's own turn is trusted.

What a wake asks for with its verbs (`next`, `complete`, `handoff`, `report`, `attempt`) goes straight to the database, not through deferred files. Those are deleted when a task fails, and a failed wake's requests must survive.

## Finishing a wake

`process_one_task` calls `finish_wake` once the task is `completed`, `failed` or `cancelled`. It takes the `after` snapshot, runs the mechanical checks, notes signs of progress, updates the budget and decides what happens next: completed, waiting, paused or sleeping until the next time. Then it writes the notices. A second call does nothing. If the finish itself fails, the assignment is paused, so that it does not wake again into the same error.

`reap_orphans` finishes a wake whose task has gone or ended without one.

## No file access under the write lock

A read from the workspace can hang on a network mount, and SQLite has one writer. Pickup and finish therefore read every file first, with no transaction open. The transaction then checks that what the reads depended on is unchanged, and otherwise everything is read again.

## Activation

Activating is the one approval. It is stored in the relay's request table, `whatsapp_skill_requests`, with kind `assignment_activation`, together with a digest of the rendered charter. On approval the digest is taken again, so a charter that was changed in between is not activated. `charter.render` is the only renderer, for the preview, `CHARTER.md` and the wake's prompt, so what the user approved is what the wake reads.
