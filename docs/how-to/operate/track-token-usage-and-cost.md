---
sidebar_label: Track token usage and cost
---

# How to track token usage and cost

This guide shows you how to see what Istota's model calls use, and how to find out what caused a rise. You need a shell on the machine for the full figures. On a Mac, leave out `sudo`. In chat, everybody can see their own.

## Know what a cost figure is

Istota shows an amount only for calls that a provider really charged by the token and reported. **A dash does not mean zero.** On a Claude subscription every cost is a dash, since the plan has one price. With a provider that does not report costs it is a dash too, although you are billed. [What a cost is](../../reference/usage.md#what-a-cost-is) has the rules.

So compare tokens to see changes, and trust your provider's bill for the total.

## Look at the totals

- In a private chat with Istota, send `!usage`. You see your last 24 hours and 30 days. An admin also sees the install by brain, and the limits of the Claude plan.
- On the admin dashboard, the Token usage card has the install, and the Users table has the last 24 hours of each user.
- On the machine:

  ```bash
  sudo istota usage --days 30
  ```

If it prints that some tasks recorded no usage, the true figure is higher.

## Find what used the tokens

Go from the broad question to the narrow one:

```bash
sudo istota usage --days 30 --by day       # when it rose
sudo istota usage --days 7 --by user       # whose tasks
sudo istota usage --days 7 --by source     # chats, jobs, briefings
sudo istota usage --days 7 --by origin     # tasks, or Istota's own work
sudo istota usage --days 7 --by model      # which model
sudo istota usage --days 7 -u alice --by source
```

Filters and groups can be combined. Add `--json` for a script. For fixed days, use `--since 2026-08-01 --until 2026-08-14`; the days are in UTC.

| What you see | What to do |
|---|---|
| `scheduled` is large | Look for a job that runs often. Give it a cheaper [`model`](../../reference/files/cron-md.md#fields), or a precheck so that it runs only when there is something to do |
| One room or user is large | [Set a cheaper model for the room](../chat/choose-a-model-for-a-room.md), or lower its effort |
| `context_triage`, `speech_gate` or `sleep_cycle` is large | These run beside the tasks. Point the `classifier` and `general` [aliases](../../reference/configuration/models-and-brain.md#modelsaliases) at a cheaper model |
| Few cached tokens on the native brain | [Turn on caching](run-the-native-brain.md#turn-on-caching) |

## Watch a Claude plan

A plan has limits for a few hours and for a week, and those are your budget. An admin sees them on the dashboard, in the Claude Code subscription card, and in `!usage`. `istota doctor` warns from 80 percent.

If the card is missing, the reading is not available. That is common on a server, whose token Anthropic often refuses for this request. Look at your account on Anthropic's site instead.

To keep going when a limit is reached, set a [backup brain](../../reference/configuration/models-and-brain.md#brain). It is billed by its own provider.

## Limit the spending

Istota has no spending limit for the install. Set one at the provider: Anthropic has it for each workspace, and OpenRouter for each key. When it is reached, calls fail, and tasks say so.

## Keep the records longer

They are deleted after 180 days. `usage_retention_days` under [`[scheduler]`](../../reference/configuration/scheduler.md#scheduler) changes that. To keep a month outside Istota, save it as JSON:

```bash
sudo istota usage --since 2026-08-01 --until 2026-08-31 --by user --json > usage-2026-08.json
```

## Check that it worked

Ask the bot something, wait for the answer, and run `sudo istota usage --days 1 --by source`. There is a row for the surface you used, with tokens in it.

## Related

- [Usage records](../../reference/usage.md)
- [How to run the native brain](run-the-native-brain.md)
- [Commands](../../reference/commands.md#usage-and-plan-limits)
