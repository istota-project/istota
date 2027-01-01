# Assignments

An assignment is a goal that the bot works on over days, in short runs called wakes, until it is met, abandoned or out of budget. "Quest", "errand" and "mission" mean the same in a chat.

## Who can use them

Administrators. For everyone else each command answers `not_admin`, and Settings has no Assignments entry. It is hidden too for an admin who has the `assignment` skill switched off.

An assignment belongs to one user. Somebody who stops being an admin keeps their running assignments running, and can no longer change them.

| From | What works |
|---|---|
| Your own turn in your private web, Talk or WhatsApp chat | Everything |
| Settings, Assignments | Everything but creating one, changing its charter and activating it |
| Your own SMS chat | List, show and pause |
| Email, jobs, shared rooms, WhatsApp groups | List and show, if the task holds your things |
| A wake | Its own notes, steps, reports, next time and proposal to finish. Not its charter, and no other assignment |
| An incognito room | Nothing |

## The charter

| Part | Rule | Default |
|---|---|---|
| Title | Up to 200 characters | Required |
| Goal | Up to 8,000 characters | Required |
| What it may do without asking | Up to 8,000 characters. An instruction to the bot; nothing checks it | |
| Done-when items | Checked or confirmed, up to 500 characters each | |
| Frozen commitments | A name of up to 64 characters and a value of up to 500. No wake can change them; that a wake keeps to them is an instruction | |
| Budget | Dollars and a number of wakes, both within the install's ceilings | Required |
| Time of one wake | Minutes, and never more than `[scheduler] task_timeout_minutes` | 20 |
| Turns of one wake | Counts on the native brain only | 60 |
| Deadline | A date, which means the end of that day, or a time, in your time zone | None |
| Check-in interval | `30m`, `6h`, `2d`, up to 366 days | `6h` |
| Finish on its own | Whether it may complete without asking you | Off |
| Model and effort | For its wakes | The install's |

A draft does nothing until you approve the exact text. Any change before that withdraws the question. After it, changes apply at once and the next wake is told. The budget is raised by a top-up.

### Checked items

The host runs these after every wake, on a file in the assignment's folder. The path has up to four parts, and a link is not followed.

| Check | Passes when |
|---|---|
| `file_parses` | The file is at most 1 MiB and reads as CSV, JSON, TOML or Markdown that is not empty |
| `csv_columns` | The CSV has every named column (up to 50), none of them blank in any row, and at least the number of rows asked for |
| `contains` | The file holds a piece of text of up to 1,000 characters, or does not, if the item says so |

A check says nothing about whether the content is true.

## States

| State | On the page | Means |
|---|---|---|
| `draft` | Draft | Not started. Spends nothing |
| `sleeping` | Sleeping | Waits for its next time |
| `active` | Running | A wake is running |
| `waiting` | Waiting | Waits for you: a step, or your answer to "It says it is done" |
| `paused` | Paused | Starts no wake until it is resumed or topped up |
| `completed` | Completed | Finished. Can be reopened, and is then paused |
| `abandoned` | Abandoned | Finished for good |

Sleeping, running, waiting and paused ones count towards `max_active_per_user`. Resuming or reopening one beyond it is refused.

## When it wakes

| Cause | |
|---|---|
| Its time | The time the last wake asked for. If it asked for none, after the check-in interval |
| Your input | A note, a step you report done, an item you confirm, a charter change, a completion you send back |
| The deadline | Once for each deadline. Not while a proposed completion waits for you |
| Wake now | |

Two wakes are at least `min_wake_interval_minutes` apart, 15 by default. An assignment that waits for you wakes on your input alone, or at the deadline.

A wake is a task of its own. It is not retried when it fails, and it cannot start further tasks. Its answer is posted nowhere and is kept as its summary.

## What a wake can reach

| | |
|---|---|
| Your files, calendar and contacts | As in your private chat |
| Stored credentials | The ones you approved under "Credentials" on its page, on their own sites, until the assignment is completed or abandoned. Access given to all rooms [does not count](credentials.md#assignments-and-jobs-without-a-room). While the [credential broker](sandbox.md) is off, every one that tasks can use |
| The network | The services Istota is set up with, and the hosts and skills you added under "Network access". Those stay until you remove them. A site that an admin [blocked](sandbox.md#allowed-and-blocked-sites) is closed all the same |
| The browser, the devbox, Google Workspace, questions to other users and every other skill that sends data out | Only if you added the skill |
| Mail | Mail to your own addresses is sent. Any other waits as a draft, whatever your Sending mail setting |
| Posting to other rooms | Refused |
| Purchases | Under the Wallet's own rules, which it cannot change |

There is no setting that gives assignments wider access as a whole. The one for scheduled jobs does not cover them.

## The budget

Dollars are list prices: what the tokens would cost at the provider's published rates. On a subscription that is not what you pay. The cost is taken from Istota's own usage records, and not from what the bot says.

- It is checked before a wake starts. A running wake is not stopped for cost, so **the budget can be exceeded by up to one wake.**
- An assignment also counts as out of budget when less is left than its cheapest wake so far has cost.
- A wake whose cost could not be measured counts as zero dollars. The number of wakes still limits it.
- A wake that was queued and never ran is not counted.
- At 75% of the dollars or of the wakes you get one notice, and another after a top-up.
- The highest budget a charter or a top-up can reach is `max_cost_usd_per_assignment` and `max_wakes_per_assignment`, 50 dollars and 500 wakes by default.

## Pauses

| Reason | When | Ends with |
|---|---|---|
| `user` | You paused it | Resume |
| `budget` | A limit is reached, before or after a wake | A top-up that leaves enough for a wake |
| `stalled` | `stall_wakes` wakes in a row without progress, 3 by default. `0` turns this off | Resume |
| `failures` | `failure_wakes` wakes in a row failed, 3 by default. `0` turns this off | Resume |
| `thrash` | One step failed four times in a row. After the third, the wake is told to do it another way or hand it to you | Resume |
| `deadline` | The wake for the deadline did not finish it | Resume, which goes on without a deadline unless you set a new one |

Progress is one of these: an item passes its check that did not before, you confirmed one, you wrote or reported something, an attempt had a result not seen before, or a checked file changed and still passes. The bot's own notes do not count.

**A pause and an abandonment let a running wake finish.** `!stop` with the task's number ends the wake alone. The assignment then sleeps and wakes again at its next time.

## Finishing

A wake can propose to finish. The host runs all checks, and refuses while one fails. Otherwise the assignment is completed at once if its charter allows that and no item is left for you. If not, it waits for Complete or Send back.

Confirming your last open item also completes it, if every check passes. While a wake runs, the confirmation is kept and applied when the wake ends.

A reopened assignment is paused, with its budget and history. The confirmations that it rested on are open again.

## Notices

They reach the bell under the push category Assignments, and the chat chosen under "Also post to".

| Notice | Goes away when |
|---|---|
| A step for you | You report it done |
| Paused, by Istota | It is resumed, topped up or abandoned |
| Says it is done | You answer |
| Budget running low | It is topped up or ends |
| Progress report | You have seen it |
| Completed, on its own or when a wake ends | You have seen it |

Dismiss takes a notice out of the bell and changes nothing about the assignment. When you complete or abandon one yourself, there is no notice.

"Also post to" can be a private web or Talk room of yours, or your own WhatsApp or SMS chat. When you approve a charter in such a chat, that chat is chosen. A shared room, an email room or a group cannot be. If the chat stops being private to you, notices go only to the bell until you pick another. For Talk, WhatsApp and SMS the message replaces the push; if it cannot be delivered, the push is sent. A notice may quote what a wake read on the web.

## The folder

`<bot folder>/assignments/<name>/` in your files.

| File | |
|---|---|
| `CHARTER.md` | Written from the record. Editing it changes nothing |
| `SCRATCHPAD.md` | The bot's notes between wakes. A change made from outside is shown to the next wake as text of unknown origin. If the file is missing or empty, the last good copy is restored |
| Others | What the wakes produced |

Nothing deletes an assignment. The folder, the record and the costs stay after it is finished. `istota user remove` moves a removed user's into the archive.

## Settings

Under [`[assignments]`](configuration/scheduler.md#assignments).

## Commands and refusals

The bot runs `istota-skill assignment <verb>` for you.

| From | Verbs |
|---|---|
| Your own turn | `create`, `set`, `item`, `frozen`, `activate`, `pause`, `resume`, `wake`, `topup`, `note`, `handoff done`, `close`, `abandon`, `reopen`, `home` |
| Any task of yours | `list`, `show` |
| A wake | `next`, `handoff`, `report`, `attempt`, `complete` |

`show` has `wake_due`, the reason it will wake at the next check (`inbox`, `time` or `deadline`), or nothing. The check runs about once a minute.

| Code | Means |
|---|---|
| `feature_disabled` | The skill is off for you or for the install |
| `not_admin` | You are not an administrator |
| `not_found` | You have no such assignment, item, step or commitment |
| `not_a_user_turn` | This needs your own turn in a private web, Talk or WhatsApp chat |
| `weak_surface` | Asked by SMS, where only pausing works |
| `no_home_room` | Notices cannot go to that chat, or it does not exist yet |
| `not_a_wake`, `wrong_assignment` | Only a wake may do this, and only on its own assignment |
| `bad_state` | Not possible in the state it is in |
| `not_met` | An item still fails its check |
| `items_changed` | The list changed during the check. Try again |
| `wake_running` | A wake is running. Try again when it has ended |
| `over_ceiling` | More budget than the install allows |
| `too_many_active` | You have as many as `max_active_per_user` allows |
| `invalid_charter`, `invalid_validator`, `invalid_duration`, `invalid_input` | A value is missing or not valid |
| `deadline_passed` | The deadline is in the past |
| `confirmation_pending` | An approval is already waiting |
| `task_unavailable` | The task that asked is not running |
| `incognito_room` | Not available in an incognito room |

An approval that comes too late starts nothing and is closed with `charter_changed`, `bad_state`, `deadline_passed`, `too_many_active`, `not_found` or `assignment_unavailable`.

## Used by

- [How to give Istota an assignment](../how-to/automate/give-istota-an-assignment.md)
- [About unattended work](../explanation/unattended-work.md)
