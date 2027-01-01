---
sidebar_label: Upgrade from an old release
---

# How to upgrade from an old release

This guide shows you how to finish an update that an ordinary `istota-stack update` cannot finish on its own. Each section says how to tell whether it applies. Most installs need only a few of them.

Update first, as in [how to update Istota](update.md). From a release older than 0.55.0 an ordinary update is refused, because the release key has changed since. [Go through 0.55.0](verify-and-rotate-the-release-key.md#follow-the-projects-rotation) then. `config.toml` is yours, and no release rewrites it, so a renamed setting stays under its old name until you change it.

## If the daemon refuses the bundled Nextcloud

Applies if the daemon's log says that `config.toml` still names `http://nextcloud`. The stack no longer runs a Nextcloud of its own. [How to move the bundled Nextcloud](../install/move-the-bundled-nextcloud.md) has both ways forward.

## If rooms still have their old identities

Applies if you come from a release that named web, Talk and phone rooms in separate ways, and have never run this step. The new release works either way, so you can choose the time.

The step needs the services that write rooms to be stopped. Leave the rest running. With the workspace in Nextcloud, Nextcloud and the mount have to be up, since the rooms' folders move too.

1. Wait until no task is running, then stop the writers:

   ```bash
   sudo istota-stack compose stop daemon web whatsapp-baileys
   ```

   Naming the WhatsApp service does no harm if you do not use it. If you do, stopping it leaves new messages with WhatsApp. Left running, it would hold them for four minutes only.

2. Move the rooms:

   ```bash
   sudo istota-stack compose run --rm --no-deps --entrypoint istota-drop daemon \
       istota init --relocate-rooms --scheduler-stopped
   ```

3. Read the result before you go on.

   | Exit | Meaning | What to do |
   |---|---|---|
   | 0 | Done | Go on |
   | 1 | Refused, and nothing was changed | `refusal: live_tasks` means that a task was still running: wait and run it again. For any other reason, fix what the line names |
   | 2 | Partly done | The lines name the rooms or users that failed, and each admin gets a notice. Go on to step 4, fix them, and repeat this at another time |

4. Start the services again:

   ```bash
   sudo istota-stack up
   ```

It is safe to run again while the services are stopped. Leave out `--scheduler-stopped` if anything else is running tasks. History, bindings and old links keep working.

## If the log warns about `[models.roles]`

That section has been renamed, and its old name is ignored. Write the values under the new name in `config.toml`:

```toml
[models.aliases]
fast = "..."
general = "..."
smart = "..."
```

If all three were the same as `[brain.native] model`, delete the old section instead. An alias that is not set uses that model.

## If you set `repos_dir` by hand

Applies only if you set `[developer] repos_dir` yourself, on a release that kept every user's repositories in one folder. Move them to a folder per user before the bot uses them:

```bash
sudo istota-stack exec python -m istota.maintenance.repos_relocate --dry-run
sudo istota-stack exec python -m istota.maintenance.repos_relocate
```

It refuses when it cannot tell whose a repository is, and does nothing when there is nothing to move.

## If you used the old devbox profile

Older releases had one devbox for everyone. It is not one of the [per-user devboxes](run-devboxes.md) and does not become one. Copy out what you want to keep, or save it with `docker commit`. Then remove the container, its `docker_devbox_home` volume and its `docker_devbox-net` network with `docker`.

## If the browser had one shared profile

The first start of the new browser container sets the old shared profile aside, under `legacy-profile/` on the browser's volume, and nobody inherits its logins. Each user [signs in again](run-the-browser-container.md#sign-in-to-a-site-for-a-user). If a parked profile is there already, neither copy is overwritten, and the browser's log says so. When you are sure that you do not need the old one, `sudo istota-stack reclaim --apply legacy-browser-profile` deletes it.

A program of your own that calls the browser's API needs the token and an `X-Istota-User` header now. `/health` answers with `per_user_profiles: true` on the new version.

## If your own scripts name the old container

The scheduler's container was `istota-istota-1` and is now `istota-daemon-1`, and its image is `istota:<tag>`. The update removes the old container, and the data stays where it is. Change scripts that name the old one.

## If credentials came from a KeePass file

Istota used to read a user's credentials from a KeePass file again and again (`vault_path`). It now keeps them itself. After the update it imports each such file one last time, removes the stored passphrase, and sends the user a notice. The file is not changed.

A file that is missing or cannot be read is tried for up to seven days. After a wrong passphrase, a damaged file or a path it may not read, it does not try again. The user then [imports the file](../connect/import-and-export-credentials.md#import-from-keepass) in Settings.

Later changes in the file have no effect. `vault_path` and `vault_sync_interval` can be removed from the settings once the notice has come. The log warns about them as long as they are there.

## If tasks could not use credentials before

The credential broker is on by default on the stack. On the first task of each user after the update, it gives access to every stored credential that has a site or that tasks may read: in all rooms, and in scheduled tasks. Only those a user declined or a task made are left out. Ask your users to look at Settings > Credentials and [narrow what is too wide](../connect/add-a-credential.md#change-who-may-use-it). Any other credential has to get a site first.

Scripts that read a value with `istota-credential get`, `run` or `env` stop working. Move them to [a placeholder](../../reference/credentials.md#using-a-stored-credential) or a skill. To find them, you can set `enforce_reveal = false` under [`[security.credential_broker]`](../../reference/configuration/security.md#securitycredential_broker) for a while: tasks can then read values again wherever the credential has access, and each read is logged as `credential_reveal`. Set it back afterwards.

## If people send voice messages

Older releases transcribed recordings with Whisper. Istota now uses [another model](../../reference/transcription.md), which is much more accurate in 14 languages and does not know the others.

1. If somebody speaks a language that is not [one of the 14](../../reference/transcription.md#languages), [choose another model](choose-a-speech-model.md).
2. On a machine with 4 GB of memory, set `[transcription] model = "cohere-nano"`. The default model needs 2 GB while it transcribes.
3. Take `WHISPER_MAX_MODEL` out of your environment, if you set it. It does nothing any more, and `[transcription] model` is the setting that chooses the model.
4. Wait for the download after the first start, 1.4 GB for the default model. Recordings are not transcribed until it is there.
5. Delete the old Whisper files: `sudo istota local-models prune` lists them, and `--yes` deletes them.

## If `[developer]` has Git tokens

Applies if `config.toml` or a credential file holds the GitLab or GitHub token that the bot used for everyone. Each user has [Git accounts of their own](../connect/connect-a-git-account.md) under Settings > Connections. The first start with such a token copies it, with the user name, default owner and reviewer beside it, to every admin and every user in `[devbox] forge_users` who has no account for that forge.

1. If `gitlab_url` or `github_url` is an `http://` address, give the server https and set the new address before you update. A token for plain http is not copied, and no task can use it.
2. After the update, check what was copied:

   ```bash
   sudo istota doctor --only developer.forge_accounts
   ```

3. When it says that a token was copied, remove it and the [settings beside it](../../reference/configuration/integrations.md#retired-account-settings). `gitlab_reviewer_id` can go in any case, since nothing reads it.

Users who are not admins need [the permission `develop`](manage-users.md#let-the-bot-write-code-for-a-user) before the bot writes code for them.

## If the bot mails other people

Answers to mail that the bot sends to somebody else go to an address made from the bot's, such as `istota+alice@example.com`, unless the bot has a domain of its own. Write to such an address from outside. If the mail bounces, turn on plus addresses at [the mail server](../connect/set-up-the-bot-mailbox.md#before-you-start), or the answers bounce too.

If an account [answers people it does not know](../chat/let-istota-answer-people-you-dont-know.md), set [`authserv_id`](../connect/set-up-the-bot-mailbox.md#check-whose-mail-counts-as-yours) under `[email]`. Without it no stranger gets an answer, and their mail is passed on to the user.

## If newsletters come to the bot's address

Applies to an install with several users. Only admins can read mail to the bot's address that belongs to nobody, so such a newsletter is missing from shared blocks, group briefings and the briefings of other users. [Set an address for newsletters](../connect/set-up-the-bot-mailbox.md#set-an-address-for-newsletters) and subscribe with that one. In a job that runs the `email` skill, `--scope shared` reads the new address. The bot's own address is `--scope bot`, for admins only.

## If ntfy or Karakeep is on a private address

Nothing is sent to such a server until you allow it. This prints the line to add under `[private_hosts]` in `config.toml`:

```bash
sudo istota doctor --only services.user_addresses
```

## If a proxy of your own is in front

- If it sets `Content-Security-Policy` or `Referrer-Policy`, take that out.
- Keep `/r/` and `/istota/relics/` out of its access log. Those addresses open [relics](../chat/make-a-small-app.md).

[How to set up ingress and TLS](set-up-ingress-and-tls.md#behind-a-reverse-proxy) has the whole list.

Without a proxy too: if you raised `max_upload_mb` or `max_attachment_mb` above 100, raise [nginx's limit and the memory of the web container](../../reference/stack.md#connection-limits) with it. A folder named `r` in `SITE_DIR` cannot be reached, so rename it.

## If your own scripts or jobs call Istota

- `istota task` needs `-u USER`, with a user that exists.
- What `browse`, `feeds` and `bookmarks` print of a page, a post or a bookmark stands between two lines that mark it as written by somebody else. A script that reads such a field has to drop its first and last line.
- A `HEARTBEAT.md` check and a task from `TASKS.md` get [no stored credential](../../reference/credentials.md#access). Use a scheduled job for work that needs one.
- A task that takes more than 2.5 GB of memory is killed, and its `/tmp` holds 512 MB. [`task_memory_max_mb`, `task_swap_max_mb` and `task_tmp_max_mb`](../../reference/configuration/scheduler.md#per-task-cgroups) change that.
- If tasks build JavaScript projects outside a devbox, [check that the image has Node.js](run-devboxes.md#build-javascript-projects-without-a-devbox).

## If you removed users before

Applies if you want to give a removed user's ID to somebody else. Older releases left some data under it. Run `sudo istota user remove --name USER` once more first. It archives what it finds. When nothing was left, it says so and exits 1.

## If you installed on a Mac from the command line

Lima has to be 2.3 or later. Run `brew upgrade lima` before the update, and `istota-stack stop` and then `istota-stack start` once after it. The Mac app brings its own.

Istota opens at `http://127.0.0.1:<port>/`. If it connects Google accounts, add `http://127.0.0.1:<port>/istota/google/callback` to the OAuth client at Google. The Mac app needs this too.

## If the database should give back its space

Applies if you come from 0.59.0 or older and people talk to the bot in rooms. Those releases stored each message in a room twice for memory search. The new one makes the two copies one on its own, but the database file stays as large as it was until you compact it. This step is optional, and you can choose the time.

1. Wait a day after the update. The copies are merged by a daily pass, and compacting before it gives back little.
2. Check that the pass has run:

   ```bash
   sudo istota-stack compose logs --since 48h daemon | grep -E 'Folded|Folding'
   ```

   `Folded` with a number says that it has. `Folding … failed` names the reason, and the next day's pass tries again. No line a day after the update means that there was nothing to merge.

3. See how much space there is to give back, and whether the disk has enough room for the work. This stops nothing:

   ```bash
   sudo istota-stack compact
   ```

4. When no important task is running, give the space back:

   ```bash
   sudo istota-stack compact --apply
   ```

   It stops Istota for up to a few minutes, cuts off a task that is running, and starts Istota again.

On a Mac, leave out `sudo`. No memory is lost. If it refuses or fails, see [what each exit code means](../../reference/cli/istota-stack.md#compact).

## Compare an old config

If your `config.toml` was written by a release that made it from environment variables, two things may differ from a new install. `[security.network] enabled` may be `false`, which gives tasks the whole network. Set it to `true`, or delete the line. For the rest, `docker/istota/config-diff.py` in the checkout compares two config files by key.

## Check that it worked

`sudo istota doctor` ends with no `FAIL` line, and `sudo istota-stack compose logs --tail 200 daemon` has no warning about a retired setting.

## Related

- [How to update Istota](update.md)
- [How to manage the stack](manage-the-stack.md)
