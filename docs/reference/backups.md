---
sidebar_label: Backups
---

# Backups

Istota backs up its databases and, where the workspace is a mount, its settings. It does not back up the workspace's files, the HTML files of [relics](configuration/core.md#relics), the credential files or the master key. A configuration backup, made by hand in the web UI, can hold the installation's credentials.

## What the daemon writes

The daemon writes these every 24 hours (`[scheduler] db_backup_interval`) and keeps the newest seven dated folders (`db_backup_retention`), and any older one that holds the newest good copy of a database.

| Copy | In the workspace | When |
|---|---|---|
| The framework database | `Backups/db/snapshots/<date>/framework/istota.db.gz.age` | always |
| A user's module databases | `Backups/db/snapshots/<date>/<user>/<module>.db.gz.age` | always |
| Row counts, and the framework database's creation id | `Backups/db/snapshots/<date>/manifest.json` | always |
| `config.toml` and the admins file | `Backups/config/<date>/config.toml.age`, `admins.age` | where the workspace is a mount |

`istota-stack up`, `update`, `setup`, `apply` and `import-standalone` copy `.env` and `host.env` to `Backups/config/<date>/` as `stack.env` and `host.env`, also only where the workspace is a mount. They hold no credential and are not encrypted. The newest set is kept past the retention. The first `setup` of an install with a Nextcloud workspace runs before the mount is up and copies nothing; the start that follows does. `istota doctor` warns under `backups.stack_files` when there are no copies.

A credential that has its own file is taken out of the `config.toml` copy. One that is written only in `config.toml` stays in it.

`[scheduler] db_backup_dir` puts the snapshots elsewhere. The config copies stay in `Backups/config/`.

| Storage | Where the snapshots end up |
|---|---|
| Full Nextcloud integration | On the Nextcloud, off the machine |
| On a Mac | In the workspace folder on the Mac, outside the VM |
| A local workspace, with or without Nextcloud | In `/srv/app/istota/data/workspace/Backups/`, on the same disk as the databases. They recover a corrupted database file, not a lost disk. `istota doctor` warns under `backups.off_volume` |

Each snapshot is taken and checked in `.backup-staging/` beside the framework database, then copied to the destination. The state directory needs free space for the largest database while a backup runs. No backup is written to a mount that is down.

## Suspect snapshots

A snapshot that looks wrong against the last good one is kept aside with `.suspect` at the end of its name, and the admins get an alert. The last good one is kept.

| What was found | Ends when |
|---|---|
| A database that held data is empty | The database holds data again |
| The framework database is another database than the last good snapshot's, as after a lost volume, when a new one is created and written to before the next backup | The last good snapshot is restored, or the new database is accepted with `--accept-new-framework` |

Until then, each backup sets that database aside again.

## What each backup gets back

| What you kept | What you get back |
|---|---|
| The configuration backup without credentials (`.toml`) | The saved settings, checked again against the new install. It is a new installation: the credentials are entered again, and no users, rooms, history or stored credentials come back |
| The configuration backup with credentials (`.kdbx`), its password, and its key file if it has one | The saved settings, the installation credentials in the file and the private push signing key. Still a new installation |
| The snapshots and config copies in `Backups/`, and the master key | The old installation: its databases, `config.toml`, admins, `.env` and `host.env`. The credential files are empty |
| All of these | The old installation with its credentials |

The `.kdbx` password opens that file only. It is not the master key.

The master key (`ISTOTA_SECRET_KEY`, kept at `/data/.secret_key`) opens the encrypted backups, and decrypts the credentials stored in the database: users' Settings > Credentials, connected services and Google tokens. The installation credentials in a `.kdbx` cannot rebuild those.

## The configuration backup

Made by an admin at Admin > Configuration.

| | Without installation secrets | With them |
|---|---|---|
| File | `istota-config-<UTC time>.toml` | `istota-config-<UTC time>.kdbx`, a KeePass file |
| `config.toml` | The text, with `"<unchanged>"` for each credential | The same, as an attachment of the entry `Configuration` |
| Credentials | None | `Deployment credentials`: the credential files. `Inline credentials`: those written in `config.toml` |
| Push signing key | No | `Push signing key`, as PEM text in the password of the entry |
| Opened with | Nothing | The password that Istota made, and the key file if one was asked for |
| Asks for confirmation | No | Yes. It counts toward the daily limit for credential exports, and every admin is told |

The `.kdbx` opens in KeePassXC without Istota. Everything is in the group `Istota installation backup`, and `Backup manifest` lists what is in the file and what is missing. `keepassxc-cli` prints a "Maximum depth of replacement" warning for the manifest, and the values are right. A `config.toml` copied out of it by hand needs its credentials filled in from `Inline credentials`. Settings > Credentials does not import this file.

It leaves out the master key, the keys for web sessions and web tokens, the browser API token, the key for Anthropic's model list, users' own credentials, everything in the databases, the admins file, `host.env`, `.env`, TLS certificates and the workspace. A credential that comes only from an environment variable outside the stack is listed as missing. A configuration or a set of credentials over 256 KiB is refused.

A backup with a push signing key has format version 2. A release from before that version refuses it.

On a restore:

| Item | Rule |
|---|---|
| The configuration | Replaces the whole document. A setting that the backup lacks goes back to its default |
| A credential | Restored only when selected. New and changed ones can be |
| Marked host only, such as the Nextcloud app password | Shown and not restored |
| A credential in a list | Without the configuration, only where the list has the same entry at that place now |
| The push signing key | Only where `[push] signing_key_path` is `push/signing.pem` in the config directory. Any other path is restored with `istota-stack push-key import`. Refused when the key on the machine changed since the review |
| A `.toml` that holds a real credential | Refused |
| Opening the file | In a process of its own, for up to 30 seconds and 1 GiB of memory, one at a time in the install, together with KeePass imports |
| Tries | Ten previews and submissions in ten minutes for each admin |

The file and its password stay in the browser, and nothing decrypted is kept on the server.

## What no backup holds

| Item | After a loss |
|---|---|
| The master key | Kept by you. On a Mac, `create` copies it into the login Keychain (service `istota.local`, account `secret-key-<instance>`) |
| `rclone.conf` | Written again with the Nextcloud app password |
| Skill plugin wheels, in `/srv/app/istota/plugins/src/` | Kept by you |
| The push signing key's public half | Written from the private key. The private key, `[push] signing_key_path` (by default `/data/config/push/signing.pem`), is only in a `.kdbx`. A new key makes every enrolled phone enroll again before it shows private previews |
| The web session key | A new one signs everyone out |
| The web token key (`ISTOTA_WEB_TOKEN_KEY`, `/data/.web_token_key`) | The Nextcloud tokens the web stored for users cannot be read, and each user connects again |
| Paired WhatsApp sessions, browser profiles, devbox homes, TLS certificates | Set up again |

## Encryption

With a master key set, which the stack always has, the snapshots and the two config copies are encrypted with [age](https://age-encryption.org/). A copy from an older release, or from an install with no master key, has no `.age` at the end of its name.

They are encrypted under a passphrase derived from the master key, not under the key itself: HKDF-SHA256 of the key, with no salt and the info string `istota-db-backup-v1`, 32 bytes written as 64 lowercase hex characters. `istota-stack restore` and `db_restore` derive it themselves. Python's standard library prints it, from the key on stdin:

```bash
python3 -c 'import hashlib, hmac, sys; key = sys.stdin.read().strip().encode(); prk = hmac.new(bytes(32), key, hashlib.sha256).digest(); print(hmac.new(prk, b"istota-db-backup-v1\x01", hashlib.sha256).hexdigest())' < key-file
```

On a server the key is in `/srv/app/istota/data/.secret_key`. On a Mac, take it from the Keychain in place of `< key-file`, by putting `security find-generic-password -s istota.local -a secret-key-istota -w |` in front of the command.

If the backup has another VM's key, use the account of that item (below).

`age` 1.0 or later (`apt install age`, `brew install age`) asks for the passphrase on the terminal:

```bash
age -d -o config.toml Backups/config/2026-11-05/config.toml.age
age -d -o admins Backups/config/2026-11-05/admins.age
age -d -o istota.db.gz Backups/db/snapshots/2026-11-05/framework/istota.db.gz.age
gunzip istota.db.gz
```

Each file takes a few seconds. A file that does not open was encrypted under a different master key, or is damaged. The passphrase opens every backup the key encrypted, so it is as private as the key. An opened `config.toml` can hold a credential.

### Which key opens a backup on a Mac

Every new VM makes a master key of its own. The first key is in the login Keychain as `istota.local`, account `secret-key-<instance>`. When that item holds an earlier VM's key, a new VM's goes into `secret-key-<instance>:2`, or the next free number, and the old item stays. The same happens when the folder has backups from an earlier VM and the Keychain has lost their key, so that you can put the key back under its own name.

A folder can hold backups under several keys, after `destroy` and `create` on the same folder. Its marker, `.istota-workspace`, then has a line for each change:

```
2026-10-01T09:30:00Z secret-key-istota:2
```

The key in that item opens the backups written from that time on. Those from before the first line, and all of them when the file is empty, take the plain name. `istota-stack restore` reads this and takes the right key. It refuses with 78 when the settings and the database snapshot it would restore have different keys. Name a day with `--date` on which both have the same one.

## What `istota-stack restore` does

It reads the workspace at `/mnt/shared` and the master key on stdin, so it works only where the workspace is a mount. It writes the master key, `config.toml`, the admins file, the databases and [some of the settings in `.env` and `host.env`](#the-settings-a-restore-takes), and makes a new web session key. The users come from the restored database. It then builds what the restored config needs and the images lack, and runs `provision.sh` when `host.env` changed. With no `stack.env` or `host.env` copy it says so, and leaves the machine's own.

It prints the date of the `config.toml` it takes, whether that copy was encrypted under the master key, and the admins it names. A copy that opens with the key was written by someone who has the key, but the encryption does not cover its date: an older copy in a newer folder looks like a new one. Nothing shows who wrote an unencrypted copy, and a database restored from one is marked. So read the admins line before you start the stack. It leaves the stack stopped, but `provision.sh` enables it to start at the next boot.

| Option | Effect |
|---|---|
| `--date YYYY-MM-DD` | That day's copies. Without it, the newest config copy, and the newest snapshot of each database that opens, so one damaged snapshot can leave databases of different days |
| `--force` | Restores a framework snapshot that holds no data, and a copy that is refused for its date or for not being encrypted |
| `--hold` | Holds the containers off the network first ([What `hold` blocks](cli/istota-stack.md#what-hold-blocks)) |

It refuses, with nothing restored and exit 1, when:

- any container of the stack is running, or no release has been installed
- the workspace holds no config copy, or no framework snapshot
- the config copy, or every framework snapshot, does not open with the key; with `--date`, that day's
- `/data/.secret_key`, `config.toml` or the admins file is there and differs from what it would write
- the database already holds tasks
- the snapshot was written by a newer release than the installed one
- the snapshot holds no data, without `--force`
- the config copy or the framework snapshot is dated in the future (after tomorrow, in UTC), without `--force`
- the config copy, its admins file or the framework snapshot is not encrypted while any config copy or snapshot in the workspace is, without `--force`
- the workspace is a host folder with no `.istota-workspace`

A module's snapshot with such a date or form is passed over for an older one, and named. Where a day has both an encrypted and an unencrypted copy, the encrypted one is taken.

Exit 2 means a partial restore: the config is in place, and the output names each database that failed. On a Mac, [`restore`](cli/istota-stack-on-the-mac.md#restore) makes the VM first and passes the key from the Keychain.

### The settings a restore takes

`stack.env` and `host.env` are not encrypted, and anything that can write to the workspace can change them. So a restore takes only the settings that describe the install, each only in the form that setup writes. The machine keeps its own value for the rest.

| Taken | From |
|---|---|
| `INGRESS`, `DOMAIN`, `TLS_CERT_SOURCE`, `ACME_EMAIL`, `LISTEN_PORT` | `host.env` |
| `DOMAIN`, `NGINX_PUBLISH`, `NGINX_PUBLISH_TLS`, `ISTOTA_WEB_INSECURE_COOKIES` | `.env` |
| `COMPOSE_PROFILES`, `NGINX_CLIENT_MAX_BODY_SIZE`, `WEB_PORT`, `BROWSER_API_PORT`, `BROWSER_VNC_PORT` | `.env` |

The first two rows are the way in to the install, and are taken together or not at all:

- `INGRESS` on the machine is not changed. If it has another value than the backup, none of the way in is taken. A machine with a `LISTEN_ADDR` or an `UPSTREAM_PROXY` and no `INGRESS` counts as `proxied`.
- With no `INGRESS` on the machine, the backup's is taken. When that is `direct`, the output says that the web UI will be served on every address of the machine.
- With `INGRESS=proxied`, they are taken only if the machine's `host.env` has a `LISTEN_ADDR` and an `UPSTREAM_PROXY`. The machine's `LISTEN_ADDR` goes into the `NGINX_PUBLISH` lines. Until then the web UI is on the machine's loopback only.

Every other setting that differs is listed at the end, with its value, under `not restored`. Among them are the release key (`RELEASE_SIGNING_KEY`), the address and the proxies of a proxied install, `HOST_LOOPBACK_ALLOW` and the rest of the Mac's loopback block, `HOST_PRIVATE_BLOCK` and `HOST_PRIVATE_ALLOW`, `SECURITY_UPDATES_ENABLED`, `SITE_DIR`, the package mirror and the `BROWSER_*_BIND` addresses. A value that looks like a credential is not printed. Check each value, then set the ones you want:

| Setting | Set with |
|---|---|
| `RELEASE_SIGNING_KEY` | `istota-stack trust-signer 'KEY'` |
| `HOST_LOOPBACK_ALLOW` on a Mac | `istota-stack allow-host-port N`, on the Mac |
| Another one of `host.env` | `istota-stack host-env 'KEY=VALUE'`, then `/srv/app/istota/src/host/provision.sh` |
| One of `.env` | A line in `/srv/app/istota/.env`, read at the next `istota-stack up` |

The two files as the backup had them are kept in `/srv/app/istota/backups/restore-<time>/`, for root to read.

## The two maintenance commands

`python -m istota.maintenance.db_backup` takes a backup now. It ends with a line such as `done: 9 snapshotted, 0 suspect, 0 error, 0 vanished`, and exits 1 on an error or when nothing was done. `--accept-new-framework` first accepts the running framework database as the one to keep.

`python -m istota.maintenance.db_restore` puts snapshots back over the databases. It needs the whole stack stopped, `web` included, and free space for a second copy of each database.

| Option | Effect |
|---|---|
| `--list` | Prints the dates there are snapshots for |
| `--framework` | The framework database |
| `--user USER --module MODULE` | One module database |
| `--all` | The framework database, and then the module databases of every user in `config.toml` or in the restored framework database. A module snapshot that holds no data is restored when there is no data there to lose |
| `--date YYYY-MM-DD` | That day's snapshot. Without it, the newest that opens |
| `--dry-run` | Says what it would restore. With `--all`, it lists the modules of the users known before the restore only |
| `--force` | Restores a snapshot that holds no data, refused otherwise as `refused_empty` |

It exits 1 when a database was refused or failed, or when the framework database had no snapshot. With `--all`, a module with no snapshot is listed as `no_snapshot` and does not change the exit status.

## Used by

- [How to back up the stack](../how-to/operate/back-up-the-stack.md)
- [How to back up and restore the configuration](../how-to/operate/back-up-and-restore-the-configuration.md)
- [How to recover a lost installation](../how-to/operate/recover-a-lost-installation.md)
- [How to back up and restore a Mac install](../how-to/operate/back-up-and-restore-a-mac-install.md)
