---
sidebar_label: istota-skill
---

# istota-skill

`istota-skill` runs the command of a [skill](../skills-index.md). Tasks use it for everything that needs a database or a credential, neither of which they can open themselves.

```bash
istota-skill SKILL [COMMAND …]
istota-skill SKILL --help                    # the commands of a skill
istota-skill SKILL COMMAND --help            # the options of one
```

```bash
istota-skill calendar list --date tomorrow
istota-skill email send --to bob@example.com --subject "Hello" --body "Hi"
istota-skill markets quote AAPL
```

It takes no options of its own before the skill, and prints a usage line when it is called without one. It returns the exit code of the skill's command. Most commands answer in JSON.

## Where a call runs

| Called from | What happens |
|---|---|
| A task | The call goes to the skill proxy over a Unix socket, named in `ISTOTA_SKILL_PROXY_SOCK`. The skill runs outside the sandbox, as the task's user, with the credentials it needs |
| A sandbox without the proxy | It is refused, because the databases are not there |
| An operator's shell without `ISTOTA_SKILL_PROXY_SOCK` | The skill runs directly, with the environment of that shell |

A task waits for an answer for as many seconds as `ISTOTA_SKILL_CLIENT_WAIT` says, which comes from [`[security] skill_client_wait_seconds`](../configuration/security.md). It exits 1 when there is no answer, when the proxy is busy for that long, and when the socket is gone.

A path that a task gives to a skill must be in the task's own folders: the ones that its sandbox shows it.

## Sets in the key-value store

A skill or a job can keep a list of things it has seen without reading the whole list back. The value is a JSON array.

```bash
istota-skill kv set-contains NAMESPACE KEY MEMBER …          # is it there; several at once give a map
istota-skill kv set-size     NAMESPACE KEY
istota-skill kv set-members  NAMESPACE KEY [--limit N] [--offset N]
istota-skill kv set-add      NAMESPACE KEY MEMBER …
istota-skill kv set-remove   NAMESPACE KEY MEMBER …
istota-skill kv set-trim     NAMESPACE KEY --keep-newest N    # drop the oldest
```

In a task, the last three are carried out after the task succeeds. `set-contains` answers `{"contains": true}` for one member. For several, `batched` is true and `contains` is a map.

| | `istota-skill kv` | [`istota kv`](istota.md#key-value-store) |
|---|---|---|
| Whose store | The task's user. `--group ID` is the store of one of their [groups](../../features/groups.md) | Any user, with `-u` |
| `set --value-file` | A file in the task's own folders | Any file that the command can read |
| Sets | Yes | No |

A value over 128 KiB cannot be given on a command line. Use `--value-file`, or a set for a list that grows. What comes from a group's store is marked as text that somebody else may have written.

## Calendar ranges

`istota-skill calendar list`, also `agenda`, takes one of these. The default is today.

| Option | Shows |
|---|---|
| `--date DAY` | One day: `today`, `tomorrow` or `YYYY-MM-DD` |
| `--week` | Seven days from today |
| `--start DAY [--end DAY]` | From one day to another, both included. `--start` alone is one day |

`--tz ZONE` says in which time zone a day begins. A range over 400 days is refused with `range_too_long`. Repeated events of a calendar feed are worked out up to 2,000 times in one request. When there are more, the answer has `"truncated": true`.

## Used by

- [About skills](../../features/skills.md)
- [Skills index](../skills-index.md)
- [Adding skills](../../development/adding-skills.md)
