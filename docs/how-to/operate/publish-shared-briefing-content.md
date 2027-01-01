---
sidebar_label: Publish shared briefing content
---

# How to publish shared briefing content

This guide shows you how to have a section, such as world headlines, made once for the whole install and read by any user's or group's briefing. Without that, each briefing fetches the same pages and pays for the same summary again.

You need to be an admin who is named in the admins file. With an empty file nobody can write shared content, also on an install with one user. The two shipped blocks, `world-headlines` and `markets-summary`, are generated all the same.

**Every user of the install can read what you publish.** If one group is to have it, [share a briefing with that group](../automate/share-a-briefing-with-a-group.md) instead.

## Choose how it is made

| You want | Use |
|---|---|
| A summary of some front pages, markets or newsletters | [A block with sources](#make-a-block-from-sources) |
| A digest that follows links and checks things | [A research task](#make-a-block-with-a-research-task) |
| Something that needs a file of yours, notes from last week or your own program | [A job of your own](#publish-from-a-job) |

## Make a block from sources

1. Open Briefings, choose the cog, Briefing settings, and then Shared blocks.
2. Choose New shared block and give it a name. Briefings refer to that name, so do not change it later.
3. Under Schedule, write when it is made, as a cron expression. The time zone is that of all shared blocks, UTC unless you [set another](../../reference/configuration/scheduler.md#briefings). Choose a time some minutes before the first briefing that reads it.
4. Under Format, choose Summarized to have the model write the section, or "As is" to take over the text without a model.
5. For Summarized, write Instructions: "The eight most important stories, neutral, one line each."
6. Choose "Add source" for each source. Only web pages, markets and newsletters can be used. Newsletters have to be sent to the [shared address](../../reference/messaging/email.md#the-shared-address): set `shared_address` under `[email]` first, and subscribe with that address.
7. Leave Trusted off. It takes effect only for a block that reads nothing but figures, such as Markets. A block with pages or mail in it is marked as text of other people whatever you choose, so that an instruction hidden in a page does not pass as yours.
8. Choose "Save shared block".

## Make a block with a research task

Follow the same steps, but choose Agent under Format. The block then has a Task prompt and no sources.

The task can read web pages and follow links, signed in as nobody. It has no user's files, memory, mail or `kv` store, and it cannot scroll or click in a page. Whatever it answers is the block. It is never trusted.

A task can take 10 to 20 minutes, and all of them, with the work for group briefings, wait for each other in one line. Leave that much time between them and before the first briefing.

If you move the prompt of a scheduled job here, take out:

1. The making of a working folder. The task has its own.
2. Anything about where the result goes, and about its form ("answer in JSON", "no introduction").
3. Scrolling and other clicks in a page.

Then copy into it what the job took from your `USER.md`, since the task does not read that.

## Publish from a job

A [scheduled job](../automate/schedule-a-job.md) of an admin can put its result into the shared store. In its entry in `CRON.md`:

```toml
publish_shared_kv = "tech-digest"
```

Briefings then find it as the shared block `tech-digest`. If the job has [`silent_unless_action`](../../reference/files/cron-md.md#quiet-jobs), what follows `ACTION:` is published, and an answer with `NO_ACTION:` leaves the last version in place. A script can write it itself, and decide whether each briefing gets a finished text or a list to summarise:

```bash
istota-skill kv set --shared briefing_shared_blocks tech-digest '{"text": "The finished section."}'
istota-skill kv set --shared briefing_shared_blocks tech-digest '{"items": [{"title": "First story", "url": "https://example.com/1"}]}'
```

The job runs in the sandbox, so a script has to be in your own folder. There is a [complete example](https://github.com/istota-project/istota/blob/main/scripts/examples/shared_kv_curation.sh) to copy.

## Use it in a briefing

Any user can: in a block, choose Add source, then Shared block, and the name. Set "Max age (hours)". **If you leave it empty, a block that stopped being made is shown however old it is.** With a number, an older one is left out.

## Check that it works

1. In the table, choose Run now from the menu of the block. A block with sources is ready within a few minutes. With a research task the table shows the task and later its outcome.
2. "regenerated" means that there is new content. "kept prior content" means that nothing usable came back, and the last version stays.
3. For a job, open its page and choose Run now there.
4. Read it in a briefing that uses it, at that briefing's next run.

If a page fails, the last good version stays. After three runs in a row of a research task without a result, you get one alert, and the block goes on trying.

## Stop or remove it

- **Stop:** edit the block and turn off Enabled. Briefings can go on reading the last version until it is too old for them.
- **Remove:** choose Delete. The last version stays here too. To remove the text as well:

  ```bash
  istota kv delete briefing_shared_blocks NAME --shared -u ADMIN
  ```

**A block that is in `config.toml`, or a shipped one, comes back at the next start of the daemon.** Turn it off instead, or take it out of the file first. For the shipped ones, `shared_blocks = []` under `[briefings]` stops them from coming back.

## Related

- [Briefings](../../reference/briefings.md)
- [How to share a briefing with a group](../automate/share-a-briefing-with-a-group.md)
- [`[[briefings.shared_blocks]]`](../../reference/configuration/scheduler.md#briefingsshared_blocks)
