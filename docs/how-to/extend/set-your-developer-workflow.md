---
sidebar_label: Set your developer workflow
---

# How to set your developer workflow

This guide shows you how to tell the bot how you want code changed: when it runs tests, whether it reviews its work, whether it merges. It is for admins, and for users an admin [lets write code](../operate/manage-users.md#let-the-bot-write-code-for-a-user).

Without instructions, the bot does what a request asks for, and no more. It makes the change, and runs tests or a review when you ask. **If that is what you want, paste nothing.** This page is for those who want a fixed routine.

## Decide where it goes

| Place | Read | Good for |
|---|---|---|
| The `developer` skill's instructions, `config/skills/developer.md` | When the bot loads that skill | The routine. This is the usual place |
| `config/USER.md` | With every message in your private rooms | What the machine can bear: "The whole suite takes an hour here. Never run it while I wait." The bot can reach a repository without having loaded the skill |
| The notes of a project's room, `CHANNEL.md` | In that room | What is true of one project |

- Write each decision in one place. Where `USER.md` and a room's notes disagree, the notes win. Between the skill's instructions and the other two there is no rule.
- **In a shared room, use the skill's instructions.** `USER.md` is not read there, and the bot takes the room's notes as information and not as orders, since anyone in the room can write them.
- Notes of a room reach nothing outside it, such as a scheduled job or your private chat.

## Write it

1. In Files, choose "Skill instructions" under the bot's name, and Edit beside `developer`. For `USER.md`, choose Configuration. For a room, choose Memory in the room's menu.
2. Paste the lines you want from the text below, and change them. Each stands for itself, and what you leave out is left to the request.
3. Press Save.

````markdown
## Development workflow

Follow these rules on every development task, without being asked each time.

- Worktree per task, always, however small the change.
- Change tiers: Fast for a change under about 30 lines in one or two files, Standard by default, Full for anything over about 150 lines or touching authentication, credentials, a migration, a delete path or the network.
- When a test gets written: first for a reported bug, for tricky pure logic and for any Full-tier change; alongside the implementation everywhere else.
- When tests run, and which: the whole test suite once, at the end of the work, plus lint and typecheck. Run it detached if it will outlast a single command, and report the exit status the run wrote to disk.
- Commit granularity: coherent steps rather than one lump, and commit before the review reads the range.
- Whether a review runs: at Standard and Full tier, after the commits exist and before the branch is pushed.
- An MR or PR rather than a merge: push the branch and open one. Merge to the default branch only when I ask for it.
- Report shape: end with what changed, the tier, which tests and checks ran and how they ended, whether a review ran, and the branch and worktree, and name this file as where these rules came from.
````

**Keep the line about the whole suite only if the suite is quick on this machine.** One that runs longer than a single command may is stopped halfway, and then tells you less than a few tests that finished.

In `USER.md` or a room's notes, keep it short. The text is sent with every message there, also those that have nothing to do with code.

The same list, with an explanation of each choice, is in `examples/WORKFLOW.md` in the bot's folder.

## What it cannot change

Your text decides how the bot works. It does not decide what it can reach:

| | Can your text change it? |
|---|---|
| Tiers, tests, commits, reviews, reports, a merge or a merge request | Yes |
| What the sandbox shows, which hosts can be reached, how long one command may run, where builds and tests run | No. These are set by the operator, and hold whatever the bot is told |
| Whether the bot may push or merge at all | No. The rights of its token and the branch protection of the server decide |
| `gh`, `glab` and `tea` commands that are refused, such as deleting a repository | No. The operator [can change the list](../../reference/configuration/integrations.md#developer). It is there against accidents |
| The rules for credentials and for deleting, the check of the project before a merge request, never editing a running install | No. The bot is told to report a conflict instead of following you. Here it is an instruction that holds, and not a wall |
| The repository's own commit hooks | Not meant to be. The bot's clones have hooks in `.githooks` turned on. A rule that has to hold belongs in the forge's checks |

**So protect the default branch on the forge** if nothing may land without you. A line in this text asks for that, and a branch protection makes sure of it.

## Check that it worked

1. Ask the bot: "Run `istota-skill skills overlays`." `developer` must be there with `binds: true`. If not, [`reason`](../../reference/files/skill-overlays.md#checking) says why. For `USER.md`, send `!memory user`.
2. Give it a small task in a repository. The report at the end should have the shape you asked for, and name the file.

## Related

- [How to adjust a skill](adjust-a-skill.md)
- [Skill overlays](../../reference/files/skill-overlays.md)
- [`[developer]`](../../reference/configuration/integrations.md#developer)
