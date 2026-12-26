---
sidebar_label: Check a new install
---

# How to check a new install

This guide shows you how to confirm that a new Istota install works, and what to do about the usual first problems.

Run the commands on the machine, as root. On a Mac, run them as yourself: the Mac's `istota-stack` and `istota` pass them into the VM. With the Mac app, install both first in Settings, under CLI Tools.

## Check it

1. See whether the stack is up:

   ```bash
   istota-stack compose ps     # on a server
   istota-stack status         # on a Mac
   ```

   `daemon`, `web` and `nginx` are running.

2. Run the self-check:

   ```bash
   istota doctor
   ```

   Every `FAIL` or `WARN` line says what to do. Soon after the first start, `runtime.speech_model` can still warn that the model is not downloaded. The [doctor checks](../../reference/doctor-checks.md) page lists them all.

3. Run a task from the command line, with your own user id in place of `alice`:

   ```bash
   istota task "Hello" -u alice -x
   ```

   An answer here means the model and its credential work.

4. Open the web address you gave setup (`http://127.0.0.1:8080` on a Mac, unless you chose another port), sign in, and send the bot a message.

5. If you connected a Nextcloud with Talk, open Talk, add the bot's user to a conversation and send a message there. It is the Nextcloud user you made for the bot. It answers in any conversation it is a member of.

## If the stack is not running

Read the daemon's log. A stack that refuses to start says why on its last lines:

```bash
istota-stack compose logs --tail 50 daemon
```

Then restart it with `istota-stack down && istota-stack up`. On a server, `systemctl status istota-stack` shows the service.

If there is no config yet, setup was not finished. Run `istota-stack setup --web` on a server, or `istota-stack create` on a Mac.

## If Claude is not signed in

This applies when you pay with a Claude subscription and skipped the token in setup.

1. On any computer with Claude Code, run `claude setup-token` and copy the token.
2. Write it to a file as `{"secrets": {"claude_code_oauth_token": "<token>"}}`, then hand the file over and restart:

   ```bash
   istota-stack put-files < token.json
   rm token.json
   istota-stack down && istota-stack up
   ```

Do not use `claude login` inside the container. The daemon takes the credential only from the token, and removes any other Claude Code credentials file when it starts.

If setup wrote a config for an API key or another provider, change the model settings first; see [How to choose a model provider](../connect/choose-a-model-provider.md).

## Next

Istota has now made a folder for you in the [workspace](../../reference/files/workspace.md). If you are new to Istota, start with [your first conversation](../../tutorials/first-conversation.md), a lesson of about fifteen minutes. From here you can also:

- Set up a [briefing](../automate/build-a-briefing.md) for a morning summary.
- [Schedule a job](../automate/schedule-a-job.md).
- [Add more users](../operate/manage-users.md).

## Related

- [Setup questions](../../reference/setup-questions.md)
- [How to manage the stack](../operate/manage-the-stack.md)
- [Skills](../../reference/skills.md)
